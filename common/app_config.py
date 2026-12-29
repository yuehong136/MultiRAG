"""类型化应用配置（配置重构 Phase 1，方案见 internal/config_bootstrap_refactor_plan.md）。

设计要点：
- 来源优先级：环境变量（``MULTIRAG_<SECTION>__<FIELD>``，双下划线逐层深入）
  > ``MULTIRAG_CONFIG_OVERLAY_FILE`` 指向的外部文件
  > configs/local.service_conf.yaml（两种文件覆盖都按顶层 section **整体替换**）
  > configs/service_conf.yaml > 模型默认值；
  前四层由 common/config_utils.read_config 合并，get_base_config 等旧读法用的是同一份结果；
- section 与字段名和 service_conf.yaml（即 ragflow 上游）1:1 镜像——上游新增配置项时
  只需在对应模型加同名字段，移植映射见 internal/ragflow_settings_porting_map.md；
- 已建模字段类型错误 → 加载即抛 AppConfigError（fail-fast，错误信息含字段路径）；
  未建模的 section/字段原样保留（extra="allow" + get_section 兜底）；
- **纯数据零副作用**：本模块不建立任何连接、不触碰 Redis/DB。
  有状态资源（docStoreConn、STORAGE_IMPL、SECRET_KEY 等）见 common/resources.py（Phase 3）。

用法：
    from common.app_config import get_app_config
    cfg = get_app_config()
    cfg.multirag.http_port          # 类型化访问
    cfg.get_section("tcadp_config")  # 未建模 section 的原样 dict
"""

import base64
import binascii
import copy
import ipaddress
import json
import os
import re
from functools import lru_cache
from typing import Any, Literal, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, PrivateAttr, SecretStr, ValidationError, field_validator, model_validator

from common.channel_secret_crypto import ChannelSecretCipherError, decode_channel_secret_key
from common.config_utils import decrypt_database_password, read_config
from common.constants import SERVICE_CONF
from common.file_utils import get_project_base_directory
from common.mcp_interactions import decode_interaction_payload_key
from common.mcp_outbound import McpOutboundConfig, service_address


class AppConfigError(RuntimeError):
    """配置加载/校验失败（信息中包含出错字段路径）。"""


class _Section(BaseModel):
    """所有 section 模型的基类：未建模字段一律保留，镜像上游新增键。"""

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def _empty_env_value_is_a_blank_not_a_null(cls, data: Any) -> Any:
        """`MULTIRAG_X__Y=`（留空）经 YAML 解析是 None，收成该字段的空值（CHN-O12）。

        env 只能传字符串，「设成空」只有留空这一种写法，语义永远是**空值**；而
        `yaml.safe_load("")` 给的是 `None`（那是「空 YAML 文档」的规则，套到单个标量上
        并不成立）。打在 `str` / `SecretStr` 字段上就是 `ValidationError` → 进程起不来，
        而 `docker/docker-compose.yml` 恰恰把「不启用 channel」写成了留空。

        **只收敛类型本身容不下 None 的 `str` / `SecretStr` 字段**：`x: str | None` 的
        `None` 是一个有意义的取值（「没有 schema」不等于「schema 叫空字符串」），
        `timeout: float | None` 更是必须留着——把它们一起收成 `""` 才是真的改坏语义。
        """
        if not isinstance(data, dict):
            return data
        coerced: dict[str, Any] | None = None
        for name, value in data.items():
            if value is not None:
                continue
            field = cls.model_fields.get(name)
            if field is None or field.annotation not in (str, SecretStr):
                continue
            if coerced is None:
                coerced = dict(data)
            coerced[name] = ""
        return data if coerced is None else coerced


# ---------------------------------------------------------------------------
# 核心 section（字段名严格镜像 service_conf.yaml）
# ---------------------------------------------------------------------------


class ServerConfig(_Section):
    """multirag section。"""

    host: str = "127.0.0.1"
    http_port: int = 9380
    secret_key: SecretStr | None = None  # >=32 characters selects a fixed shared key; otherwise Redis fallback
    admin_require_superuser: bool = False


class PostgresConfig(_Section):
    name: str = "postgresql"
    dbname: str = "postgres"
    user: str = ""
    password: str = ""
    host: str = "127.0.0.1"
    port: int = 5432
    max_connections: int = 100
    stale_timeout: int = 30


class RedisConfig(_Section):
    """redis section（host 字段形如 'host:port'）。"""

    db: int = 1
    username: str = ""
    password: str = ""
    host: str = "127.0.0.1:6379"


def is_service_host(host: str) -> bool:
    """Only a bare DNS name, container name or IP can appear in service inventory."""
    if not host or host == "-" or "%" in host:
        return False
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            return False
        return True
    return re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.?", host) is not None


class ClickHouseConfig(_Section):
    """Optional analytics database. The admin process probes its HTTP interface."""

    enabled: bool = False
    host: str = "localhost"
    port: int = 9900
    http_port: int = 18123
    user: str = "multirag"
    password: SecretStr = SecretStr("")
    database: str = "multirag"
    secure: bool = False


class MinioConfig(_Section):
    user: str = ""
    password: str = ""
    host: str = "127.0.0.1:9000"
    region: str = ""
    bucket: str = ""
    prefix_path: str = ""
    workflow_bucket: str = ""


class S3LikeConfig(_Section):
    """s3 / oss section；AWS_S3 使用 region_name，OSS 使用 region。"""

    access_key: str = ""
    secret_key: str = ""
    bucket: str = ""
    endpoint_url: str = ""
    region: str = ""
    region_name: str = ""
    prefix_path: str = ""
    addressing_style: str = ""
    signature_version: str = ""


class AzureConfig(_Section):
    auth_type: str = ""
    account_url: str = ""
    client_id: str = ""
    secret: str = ""
    tenant_id: str = ""
    container_name: str = ""
    cloud: str = ""


class GcsConfig(_Section):
    bucket: str = ""
    prefix_path: str = ""
    endpoint_url: str = ""


class EsLikeConfig(_Section):
    """es / os section（结构相同）。"""

    hosts: str = ""
    username: str = ""
    password: str = ""


class MilvusConfig(_Section):
    hosts: str = ""
    username: str = ""
    password: str = ""
    db_name: str = ""
    token: str = ""
    timeout: float | None = None
    kwargs: dict[str, Any] | None = None


class InfinityConfig(_Section):
    uri: str = "infinity:23817"
    postgres_port: int = 5432
    db_name: str = "default_db"
    pool_max_size: PositiveInt = 4


class SereneDBConfig(_Section):
    """PostgreSQL wire settings for document storage, independent of application data."""

    host: str = "serenedb"
    port: int = Field(default=7890, ge=1, le=65535)
    user: str = "postgres"
    password: str = Field(default="", repr=False)
    db_name: str = "postgres"
    sslmode: Literal["disable", "require", "verify-ca", "verify-full"] = "disable"

    @field_validator("host", "user", "db_name")
    @classmethod
    def require_name(cls, value: str) -> str:
        if not value.strip() or "\x00" in value:
            raise ValueError("expected a non-blank connection setting")
        return value


class SchemeConfig(_Section):
    """oceanbase / seekdb / opendal 类 section：scheme + 自由 config。"""

    scheme: str = ""
    config: dict[str, Any] | None = None


class VastbaseConfig(_Section):
    database: str = ""
    user: str = ""
    password: str = ""
    host: str = "127.0.0.1"
    port: int = 5432
    max_connections: int = 100
    schema_: str | None = None

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    def __init__(self, **data: Any) -> None:
        # yaml 键名是 schema（与 BaseModel.schema 冲突），入模时改存 schema_
        if "schema" in data:
            data.setdefault("schema_", data.pop("schema"))
        super().__init__(**data)


class BrowserFetchConfig(_Section):
    """A single worker's shared browser budget for document and runtime uploads."""

    concurrency: PositiveInt = 2
    acquire_timeout: float = Field(default=5.0, ge=0, allow_inf_nan=False)
    timeout: float = Field(default=60.0, gt=0, allow_inf_nan=False)


class SmtpConfig(_Section):
    mail_server: str = ""
    mail_port: int = 0
    mail_use_ssl: bool = True
    mail_use_tls: bool = False
    mail_username: str = ""
    mail_password: str = ""
    mail_default_sender: list[str] = []
    mail_frontend_url: str = ""


class FeishuLoginConfig(_Section):
    """部署级飞书网页登录（基础层，EIM-ADR-29）。

    每一项都是可选的：留空的项由管理后台填写；部署配置写了的项优先生效，
    并在后台显示为「由部署配置管理」、不可修改。
    """

    enabled: bool | None = None
    app_id: str = ""
    app_secret: SecretStr = SecretStr("")
    domain: Literal["feishu", "lark"] | None = None
    redirect_uri: str = ""
    registration: Literal["closed", "approval", "open"] | None = None
    allowed_tenant_keys: list[str] | None = None
    # 飞书授权页写明使用 PKCE 时「暂时搭配 v2 换 token」，v3 收到 code_verifier
    # 回 20049（2026-12-07 实测）。飞书支持后切 v3：两者请求与返回结构相同。
    token_endpoint_version: Literal["v2", "v3"] = "v2"
    # 企业 TLS 检查代理或私有 CA：PEM 证书（绝对路径），只追加给飞书登录的请求，
    # 不改全局信任；仅部署配置可设。
    extra_ca_bundle_file: str = ""
    # 每个客户端地址（IPv6 按 /64）、每个登录用户每分钟最多发起几次飞书登录；0 不限。
    # 发起无需登录，每次都在 Redis 留一条 10 分钟的流程记录。仅部署配置可设。
    start_limit_per_minute: int = Field(default=120, ge=0)

    @field_validator("app_id")
    @classmethod
    def validate_app_id(cls, value: str) -> str:
        """App ID 原样参与身份键，拒绝首尾空白与超长值。"""
        if value != value.strip() or len(value) > 128:
            raise ValueError("feishu app_id must be a trimmed value of at most 128 characters")
        return value

    @field_validator("redirect_uri")
    @classmethod
    def validate_redirect_uri(cls, value: str) -> str:
        """回调地址必须与飞书后台登记的重定向 URL 逐字一致。"""
        return validate_login_redirect_uri(value, "feishu redirect_uri")

    @field_validator("extra_ca_bundle_file")
    @classmethod
    def validate_extra_ca_bundle_file(cls, value: str) -> str:
        if value and (value != value.strip() or not os.path.isabs(value)):
            raise ValueError("feishu extra_ca_bundle_file must be a canonical absolute path")
        return value

    @field_validator("allowed_tenant_keys")
    @classmethod
    def validate_allowed_tenant_keys(cls, value: list[str] | None) -> list[str] | None:
        """空列表与未配置同义：放行飞书应用可用范围内的所有组织。"""
        if value is not None and any(not key or key != key.strip() for key in value):
            raise ValueError("feishu allowed_tenant_keys must not contain empty or padded values")
        return value


class AuthenticationConfig(_Section):
    enable_register: bool = True
    client: dict[str, Any] = {}
    site: dict[str, Any] = {}
    disable_password_login: bool = False
    feishu: FeishuLoginConfig = Field(default_factory=FeishuLoginConfig)


_IDENTITY_HMAC_KEY_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_IDENTITY_HMAC_MIN_KEY_BYTES = 32


def _valid_identity_hmac_key_id(value: str) -> bool:
    return 1 <= len(value) <= 64 and value.isascii() and all(char in _IDENTITY_HMAC_KEY_ID_CHARS for char in value)


def _decode_identity_hmac_key(encoded: str) -> bytes:
    """Strictly decode one canonical base64url identity HMAC key."""
    if not encoded or encoded != encoded.strip():
        raise ValueError("identity HMAC key must be canonical URL-safe base64")

    unpadded = encoded.rstrip("=")
    padding_length = len(encoded) - len(unpadded)
    if not unpadded or padding_length > 2 or any(char not in _IDENTITY_HMAC_KEY_ID_CHARS for char in unpadded):
        raise ValueError("identity HMAC key must be canonical URL-safe base64")

    try:
        decoded = base64.b64decode(
            unpadded + "=" * (-len(unpadded) % 4),
            altchars=b"-_",
            validate=True,
        )
    except (ValueError, binascii.Error) as exc:
        raise ValueError("identity HMAC key must be canonical URL-safe base64") from exc

    canonical_padded = base64.urlsafe_b64encode(decoded).decode("ascii")
    if encoded not in {canonical_padded, canonical_padded.rstrip("=")}:
        raise ValueError("identity HMAC key must be canonical URL-safe base64")
    if len(decoded) < _IDENTITY_HMAC_MIN_KEY_BYTES:
        raise ValueError("identity HMAC key must decode to at least 32 bytes")
    return decoded


class IdentityProvisioningConfig(_Section):
    """Runtime key ownership for I6 link codes and binding fingerprints.

    The empty default preserves startup compatibility while identity
    provisioning is not wired into the process. The future runtime assembly
    must call :meth:`require_hmac_keyring` before enabling that identity path.
    """

    # Pydantic otherwise renders the original keyring as ``input_value`` when
    # a validator rejects key material. Keep this on every public validation
    # boundary that can own the nested secret, including AppConfig below.
    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    active_key_id: str = ""
    hmac_keyring: dict[str, SecretStr] = Field(default_factory=dict)

    @field_validator("active_key_id")
    @classmethod
    def validate_active_key_id(cls, value: str) -> str:
        if value and not _valid_identity_hmac_key_id(value):
            raise ValueError("active_key_id must contain 1..64 ASCII alphanumeric, '_' or '-' characters")
        return value

    @field_validator("hmac_keyring", mode="before")
    @classmethod
    def normalize_hmac_keyring(cls, value: Any) -> Any:
        if value is None or value == "":
            return {}
        if type(value) is not dict:
            return value
        if any(type(key_id) is not str or type(secret) not in (str, SecretStr) for key_id, secret in value.items()):
            raise ValueError("hmac_keyring must map string key ids to string secrets")
        return value

    @field_validator("hmac_keyring")
    @classmethod
    def validate_hmac_keyring(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for key_id, secret in value.items():
            if not _valid_identity_hmac_key_id(key_id):
                raise ValueError("hmac_keyring key ids must contain 1..64 ASCII alphanumeric, '_' or '-' characters")
            _decode_identity_hmac_key(secret.get_secret_value())
        return value

    def require_hmac_keyring(self) -> dict[str, bytes]:
        """Return decoded active+retired keys or fail before identity starts."""
        if not self.active_key_id:
            raise AppConfigError("identity.provisioning.active_key_id is required when identity provisioning is enabled")
        if not _valid_identity_hmac_key_id(self.active_key_id):
            raise AppConfigError("identity.provisioning.active_key_id is invalid")
        if not self.hmac_keyring:
            raise AppConfigError("identity.provisioning.hmac_keyring is required when identity provisioning is enabled")
        if self.active_key_id not in self.hmac_keyring:
            raise AppConfigError("identity.provisioning.active_key_id must name a key in hmac_keyring")
        try:
            return {key_id: _decode_identity_hmac_key(secret.get_secret_value()) for key_id, secret in self.hmac_keyring.items()}
        except (AttributeError, TypeError, ValueError) as exc:
            raise AppConfigError("identity.provisioning.hmac_keyring is invalid") from exc


class EnterpriseSubjectResolutionConfig(_Section):
    """Disabled-by-default selection of one server-owned I5 resolver."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    resolver: str = "feishu_employee_number"

    @field_validator("resolver")
    @classmethod
    def validate_resolver(cls, value: str) -> str:
        if not value or value != value.strip() or not value.isascii() or len(value) > 64 or not all(char.islower() or char.isdigit() or char == "_" for char in value):
            raise ValueError("enterprise subject resolver must be a canonical registry name")
        return value

    def require_enabled(self) -> Self:
        if not self.enabled:
            raise AppConfigError("identity.enterprise_subject_resolution is disabled")
        return self


def _validate_canonical_https_uri(value: str, field_name: str) -> str:
    if not value or value != value.strip() or not value.isascii() or len(value) > 4096:
        raise ValueError(f"{field_name} must be a non-empty canonical HTTPS URI")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.hostname is None:
        raise ValueError(f"{field_name} must be an absolute HTTPS URI with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not contain a query or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} must contain a valid port") from exc
    return value


def _valid_oauth_scope_token(value: str) -> bool:
    return 1 <= len(value) <= 128 and value.isascii() and all("!" <= char <= "~" and char not in {'"', "\\"} for char in value)


class McpIssuerEnterpriseSubjectConfig(_Section):
    """Exact resource-local enterprise subject authority."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    subject_type: Literal["employee_no", "talent_id", "workcode"]
    issuer: str
    issuer_tenant: str

    @field_validator("issuer", "issuer_tenant")
    @classmethod
    def validate_subject_authority(cls, value: str) -> str:
        if not value or value != value.strip() or len(value) > 255:
            raise ValueError("enterprise subject authority must be a non-empty canonical value")
        return value


class McpIssuerResourceConfig(_Section):
    """One server-owned MCP resource registry entry."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    audience: str = ""
    registered_scopes: list[str] = Field(default_factory=list)
    allow_provider_identity: bool = False
    enterprise_subject: McpIssuerEnterpriseSubjectConfig | None = None

    @field_validator("audience")
    @classmethod
    def validate_audience(cls, value: str) -> str:
        return _validate_canonical_https_uri(value, "audience")

    @field_validator("registered_scopes")
    @classmethod
    def validate_registered_scopes(cls, value: list[str]) -> list[str]:
        if not value or len(value) != len(set(value)) or any(not _valid_oauth_scope_token(scope) for scope in value):
            raise ValueError("registered_scopes must contain unique RFC 6749 scope tokens")
        return value


class McpIssuerFileKeyProviderConfig(_Section):
    """File-backed A2 signer configuration; private path is always redacted."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    kind: Literal["file"] = "file"
    active_key_id: str = ""
    private_key_file: SecretStr = SecretStr("")
    public_key_files: dict[str, str] = Field(default_factory=dict)

    @field_validator("active_key_id")
    @classmethod
    def validate_active_key_id(cls, value: str) -> str:
        if value and not _valid_identity_hmac_key_id(value):
            raise ValueError("active_key_id must contain 1..64 ASCII alphanumeric, '_' or '-' characters")
        return value

    @field_validator("public_key_files")
    @classmethod
    def validate_public_key_files(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 32:
            raise ValueError("public_key_files may contain at most 32 keys")
        for key_id, path in value.items():
            if not _valid_identity_hmac_key_id(key_id) or not path or not os.path.isabs(path):
                raise ValueError("public_key_files requires valid key ids and absolute paths")
        return value

    @model_validator(mode="after")
    def validate_complete_file_provider(self) -> Self:
        private_path = self.private_key_file.get_secret_value()
        if not self.active_key_id or not private_path or not os.path.isabs(private_path):
            raise ValueError("file key provider requires active_key_id and an absolute private_key_file")
        if self.active_key_id not in self.public_key_files:
            raise ValueError("active_key_id must name a key in public_key_files")
        return self


class McpIssuerConfig(_Section):
    """Disabled-by-default first-party EIM-A2 Authorization issuer."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    issuer: str = ""
    client_id: str = ""
    ttl_seconds: int = Field(default=300, ge=1, le=300)
    clock_skew_seconds: Literal[30] = 30
    jwks_cache_ttl_seconds: int = Field(default=300, ge=1, le=86_400)
    resources: dict[str, McpIssuerResourceConfig] = Field(default_factory=dict)
    key_provider: McpIssuerFileKeyProviderConfig | None = None

    @field_validator("issuer")
    @classmethod
    def validate_issuer(cls, value: str) -> str:
        return _validate_canonical_https_uri(value, "issuer") if value else value

    @field_validator("client_id")
    @classmethod
    def validate_client_id(cls, value: str) -> str:
        if value and (len(value) > 128 or not value.isascii() or any(not "!" <= char <= "~" for char in value)):
            raise ValueError("client_id must be 1..128 canonical ASCII characters")
        return value

    @field_validator("resources")
    @classmethod
    def validate_resources(cls, value: dict[str, McpIssuerResourceConfig]) -> dict[str, McpIssuerResourceConfig]:
        if len(value) > 32 or any(not _valid_identity_hmac_key_id(name) for name in value):
            raise ValueError("resources must use valid names and contain at most 32 entries")
        audiences = [resource.audience for resource in value.values()]
        if len(audiences) != len(set(audiences)):
            raise ValueError("resource audiences must be unique")
        return value

    @model_validator(mode="after")
    def validate_enabled_issuer(self) -> Self:
        if not self.enabled:
            return self
        if not self.issuer or not self.client_id or not self.resources or self.key_provider is None:
            raise ValueError("enabled MCP issuer requires issuer, client_id, resources and key_provider")
        return self

    @property
    def minimum_retired_key_retention_seconds(self) -> int:
        return self.ttl_seconds + self.clock_skew_seconds + self.jwks_cache_ttl_seconds

    def require_enabled(self) -> Self:
        if not self.enabled:
            raise AppConfigError("identity.mcp_issuer is disabled")
        return self


class McpDelegationConfig(_Section):
    """Disabled-by-default immutable P3 policy artifact configuration."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    tool_policy_file: str = ""
    grant_policy_file: str = ""
    tls_ca_bundle_file: str = ""

    @field_validator("tool_policy_file", "grant_policy_file", "tls_ca_bundle_file")
    @classmethod
    def validate_policy_path(cls, value: str) -> str:
        if value and (value != value.strip() or not os.path.isabs(value)):
            raise ValueError("MCP delegation file paths must be canonical absolute paths")
        return value

    @model_validator(mode="after")
    def validate_enabled_delegation(self) -> Self:
        if self.enabled and (not self.tool_policy_file or not self.grant_policy_file):
            raise ValueError("enabled MCP delegation requires both policy files")
        return self

    def require_enabled(self) -> Self:
        if not self.enabled:
            raise AppConfigError("identity.mcp_delegation is disabled")
        return self


class McpInteractionsConfig(_Section):
    """Disabled-by-default U14 persistence and recovery limits."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    payload_encryption_keys: list[SecretStr] = Field(default_factory=list)
    ttl_seconds: PositiveInt = 600
    lease_seconds: PositiveInt = 30
    poll_seconds: float = Field(default=1.0, gt=0, le=60)
    batch_size: PositiveInt = Field(default=10, le=100)
    max_rounds: PositiveInt = Field(default=5, le=20)
    max_payload_bytes: PositiveInt = Field(default=65_536, le=1_048_576)

    @field_validator("payload_encryption_keys", mode="before")
    @classmethod
    def lift_payload_keyring(cls, value: Any) -> Any:
        if value is None or value == "":
            return []
        if isinstance(value, str | SecretStr):
            return [value]
        return value

    @field_validator("payload_encryption_keys")
    @classmethod
    def validate_payload_keyring(
        cls,
        value: list[SecretStr],
    ) -> list[SecretStr]:
        decoded: list[bytes] = []
        for secret in value:
            decoded.append(decode_interaction_payload_key(secret.get_secret_value()))
        if len(set(decoded)) != len(decoded):
            raise ValueError("payload_encryption_keys must be unique")
        return value

    @model_validator(mode="after")
    def validate_enabled_interactions(self) -> Self:
        if self.enabled and not self.payload_encryption_keys:
            raise ValueError("enabled MCP interactions require payload_encryption_keys")
        return self

    def require_enabled(self) -> Self:
        if not self.enabled:
            raise AppConfigError("identity.mcp_interactions is disabled")
        if not self.payload_encryption_keys:
            raise AppConfigError("identity.mcp_interactions payload key ring is unavailable")
        return self


class IdentityReconciliationConfig(_Section):
    """Disabled-by-default limits for bounded I8 reconciliation."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    poll_seconds: float = Field(default=1.0, gt=0, le=60)
    seed_interval_seconds: float = Field(default=60.0, gt=0, le=3_600)
    cycle_interval_seconds: PositiveInt = Field(default=21_600, le=604_800)
    active_window_seconds: PositiveInt = Field(default=2_592_000, le=31_536_000)
    lease_seconds: PositiveInt = Field(default=60, ge=15, le=300)
    probe_safety_margin_seconds: float = Field(default=5.0, gt=0, le=60)
    probe_interval_seconds: float = Field(default=1.0, ge=0.1, le=60)
    backoff_initial_seconds: PositiveInt = Field(default=5, le=3_600)
    backoff_max_seconds: PositiveInt = Field(default=300, le=86_400)
    not_found_confirmation_seconds: PositiveInt = Field(
        default=21_600,
        le=604_800,
    )
    degrade_after_failures: PositiveInt = Field(default=3, le=100)
    max_tighten_per_cycle: PositiveInt = Field(default=10, le=1_000)

    @model_validator(mode="after")
    def validate_reconciliation_limits(self) -> Self:
        if self.backoff_initial_seconds > self.backoff_max_seconds:
            raise ValueError(
                "identity reconciliation initial backoff must not exceed its maximum",
            )
        if self.probe_safety_margin_seconds >= self.lease_seconds:
            raise ValueError(
                "identity reconciliation probe safety margin must be shorter than its lease",
            )
        if self.not_found_confirmation_seconds < self.cycle_interval_seconds:
            raise ValueError(
                "identity reconciliation not-found confirmation must span at least one cycle",
            )
        return self

    def require_enabled(self) -> Self:
        if not self.enabled:
            raise AppConfigError("identity.reconciliation is disabled")
        return self


class IdentityConfig(_Section):
    """Enterprise identity runtime configuration."""

    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    provisioning: IdentityProvisioningConfig = Field(default_factory=IdentityProvisioningConfig)
    enterprise_subject_resolution: EnterpriseSubjectResolutionConfig = Field(
        default_factory=EnterpriseSubjectResolutionConfig,
    )
    mcp_issuer: McpIssuerConfig = Field(default_factory=McpIssuerConfig)
    mcp_delegation: McpDelegationConfig = Field(default_factory=McpDelegationConfig)
    mcp_interactions: McpInteractionsConfig = Field(default_factory=McpInteractionsConfig)
    reconciliation: IdentityReconciliationConfig = Field(
        default_factory=IdentityReconciliationConfig,
    )

    @model_validator(mode="after")
    def validate_delegation_has_issuer(self) -> Self:
        if self.mcp_delegation.enabled and not self.mcp_issuer.enabled:
            raise ValueError("identity.mcp_delegation requires identity.mcp_issuer")
        return self


# ---------------------------------------------------------------------------
# user_default_llm：收编 settings._parse_model_entry / _resolve_per_model_config
# ---------------------------------------------------------------------------

_DEFAULT_PARSERS = "naive:General,qa:Q&A,resume:Resume,manual:Manual,table:Table,paper:Paper,book:Book,laws:Laws,presentation:Presentation,picture:Picture,one:One,audio:Audio,email:Email"


def _parse_model_entry(entry: Any) -> dict[str, Any]:
    """与 settings._parse_model_entry 语义一致（有 characterization 测试钉板）。"""
    if isinstance(entry, str):
        return {"name": entry, "factory": None, "api_key": None, "base_url": None}
    if isinstance(entry, dict):
        name = entry.get("name") or entry.get("model") or ""
        return {
            "name": name,
            "factory": entry.get("factory"),
            "api_key": entry.get("api_key"),
            "base_url": entry.get("base_url"),
        }
    return {"name": "", "factory": None, "api_key": None, "base_url": None}


class ResolvedModelConfig(BaseModel):
    """default_models 中单个模型解析后的最终形态（等价旧 CHAT_CFG 等 dict）。"""

    model_config = ConfigDict(frozen=True)

    model: str = ""
    factory: str = ""
    api_key: str = ""
    base_url: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"model": self.model, "factory": self.factory, "api_key": self.api_key, "base_url": self.base_url}


class UserDefaultLLMConfig(_Section):
    factory: str = ""
    api_key: str | None = None
    base_url: str = ""
    allowed_factories: list[str] | None = None
    parsers: str = _DEFAULT_PARSERS
    default_models: dict[str, Any] = {}

    def resolved_model(self, kind: str) -> ResolvedModelConfig:
        """解析 default_models 中的一项（kind 如 'chat_model'）。

        规则与旧 settings._resolve_per_model_config 一致：
        entry 自带字段优先，缺失回退 user_default_llm 顶层兜底；
        name 无 '@' 且能确定 factory 时拼接为 'name@factory'。
        """
        if kind in {"image2text_model", "vision_model"}:
            kind = "vision_model" if "vision_model" in self.default_models else "image2text_model"
        entry = _parse_model_entry(self.default_models.get(kind, ""))
        name = (entry.get("name") or "").strip()
        m_factory = entry.get("factory") or self.factory or ""
        m_api_key = entry.get("api_key") or self.api_key or ""
        m_base_url = entry.get("base_url") or self.base_url or ""
        if name and "@" not in name and m_factory:
            name = f"{name}@{m_factory}"
        return ResolvedModelConfig(model=name, factory=m_factory, api_key=m_api_key, base_url=m_base_url)


class TaskExecutorConfig(_Section):
    """task_executor section。"""

    message_queue_type: str = "redis"
    # Prometheus /metrics（core/svr/executor_metrics.py）；实际监听口 =
    # metrics_port + worker 序号（多 worker 同机不撞口）。9091 被 milvus 占用，勿用
    metrics_enabled: bool = True
    metrics_port: int = 9464


class LogConfig(_Section):
    """各进程独立写日志，轮转参数与 Go 服务共用。"""

    max_size: int = Field(default=100, ge=0)
    max_backups: int = Field(default=10, ge=0)
    max_age: int = Field(default=30, ge=0)
    compress: bool = True


class ObservabilityConfig(_Section):
    """observability section：OTel 追踪开关与导出目标（初始化单点见 common/observability.py）。"""

    enabled: bool = False
    # OTLP gRPC 端点；本地 Jaeger 见 docker/docker-compose-observability.yml
    otlp_endpoint: str = "http://localhost:4317"
    # 空值时取 OTEL_SERVICE_NAME 环境变量，再退回按入口进程推导
    service_name: str = ""
    # 根 logger 输出格式：json（结构化，默认）| plain（旧文本格式，本地调试可读）
    log_format: str = "json"
    # 租户可配的 Langfuse host 白名单（SSRF 出网边界，api/apps/langfuse_app.py 消费）：
    # 空=拒绝解析到私网/环回/link-local/保留段的 host；非空=只接受清单内的 hostname
    # （内网自部署 Langfuse 在此显式放行）
    langfuse_allowed_hosts: list[str] = []

    def grpc_target(self) -> tuple[str, int, bool]:
        """Return the exporter's host, port and TLS flag without ever logging a raw URL."""
        endpoint = self.otlp_endpoint
        try:
            url = urlsplit(endpoint if "://" in endpoint else "//" + endpoint)
            if url.scheme in ("", "http", "https") and url.username is None and url.hostname and is_service_host(url.hostname) and url.port:
                # Match the SDK's trace-specific override, general override and
                # scheme fallback. An explicit HTTPS endpoint always uses TLS.
                override = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_INSECURE", os.environ.get("OTEL_EXPORTER_OTLP_INSECURE"))
                insecure = override.lower() == "true" if override is not None else url.scheme == "http"
                return url.hostname, url.port, url.scheme == "https" or not insecure
        except ValueError:
            raise ValueError("Invalid observability.otlp_endpoint") from None
        raise ValueError("Invalid observability.otlp_endpoint")


def _is_loopback_host(host: str) -> bool:
    if host.rstrip(".").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_http_origin(value: str, field_name: str) -> str:
    if not value:
        return value
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.hostname is None:
        raise ValueError(f"{field_name} must be an http or https URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{field_name} must not contain a query or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError(f"{field_name} must use the origin root path")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} must contain a valid port") from exc
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise ValueError(f"{field_name} requires https for non-loopback hosts")
    return value


def validate_login_redirect_uri(value: str, field_name: str) -> str:
    """校验第三方登录回调地址：完整 http(s) URL，无凭据、查询串或片段。

    片段会让提供方把 ``code`` 拼到 ``#`` 之后，查询串会让「逐字匹配」变得含糊，
    所以两者都拒绝；非回环主机必须用 https。空串表示未配置。
    """
    if not value:
        return value
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.hostname is None:
        raise ValueError(f"{field_name} must be an http or https URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field_name} must not contain userinfo")
    if parsed.query or parsed.fragment or "#" in value or "?" in value:
        raise ValueError(f"{field_name} must not contain a query or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"{field_name} must contain a valid port") from exc
    if parsed.scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise ValueError(f"{field_name} requires https for non-loopback hosts")
    return value


class FeishuChannelConfig(_Section):
    """本机飞书长连接 Channel 配置；默认关闭且不要求凭据。"""

    enabled: bool = False
    app_id: str = ""
    app_secret: SecretStr = SecretStr("")
    domain: Literal["feishu", "lark"] = "feishu"
    multirag_base_url: str = ""
    agent_id: str = ""
    agent_api_token: SecretStr = SecretStr("")
    release_marker: str = ""
    allowed_open_ids: list[str] = Field(default_factory=list)
    queue_size: PositiveInt = 100
    followup_queue_size: PositiveInt = 5
    worker_concurrency: PositiveInt = 2
    session_ttl_seconds: PositiveInt = 86400
    dedupe_ttl_seconds: PositiveInt = 86400
    max_question_chars: PositiveInt = 4000
    max_answer_chars: PositiveInt = 4000
    connect_timeout_seconds: PositiveInt = 5
    total_timeout_seconds: PositiveInt = 120
    leader_ttl_seconds: PositiveInt = 30
    leader_renew_seconds: PositiveInt = 10

    @field_validator("multirag_base_url")
    @classmethod
    def validate_multirag_base_url(cls, value: str) -> str:
        """限制 Agent API 基址结构，并只允许回环主机使用明文 HTTP。"""
        return _validate_http_origin(value, "multirag_base_url")

    @field_validator("allowed_open_ids")
    @classmethod
    def validate_allowed_open_ids(cls, value: list[str]) -> list[str]:
        """空列表表示依赖飞书应用可用范围；配置列表时不接受空主体。"""
        if any(not open_id.strip() for open_id in value):
            raise ValueError("allowed_open_ids must not contain empty values")
        return value

    @model_validator(mode="after")
    def validate_enabled_configuration(self) -> Self:
        """启用时拒绝不完整凭据和无法安全续租的时序。"""
        if not self.enabled:
            return self

        required_strings = {
            "app_id": self.app_id,
            "multirag_base_url": self.multirag_base_url,
            "agent_id": self.agent_id,
            "release_marker": self.release_marker,
        }
        missing = [name for name, value in required_strings.items() if not value.strip()]
        if not self.app_secret.get_secret_value().strip():
            missing.append("app_secret")
        if not self.agent_api_token.get_secret_value().strip():
            missing.append("agent_api_token")
        if missing:
            raise ValueError(f"enabled feishu channel requires non-empty fields: {', '.join(missing)}")

        if self.leader_renew_seconds >= self.leader_ttl_seconds:
            raise ValueError("leader_renew_seconds must be less than leader_ttl_seconds")
        return self


class ChannelControlConfig(_Section):
    """Channel 控制面与独立 Runtime 的进程级安全配置。"""

    # 主密钥是一个**有序密钥环**：第 0 把是 active（负责加密新凭据），其余只用于解密
    # 存量密文。轮换 = 把新密钥插到最前面、旧密钥留在后面，而不是原地替换（CHN-O7）。
    # 单把密钥的标量写法继续有效，等价于长度为 1 的密钥环。
    secret_encryption_key: list[SecretStr] = []
    internal_api_token: SecretStr = SecretStr("")
    runtime_api_base_url: str = ""
    reconcile_interval_seconds: PositiveInt = 10
    runtime_heartbeat_seconds: PositiveInt = 15
    session_ttl_seconds: PositiveInt = 86_400
    dedupe_ttl_seconds: PositiveInt = 86_400

    @field_validator("runtime_api_base_url")
    @classmethod
    def validate_runtime_api_base_url(cls, value: str) -> str:
        return _validate_http_origin(value, "runtime_api_base_url")

    @field_validator("secret_encryption_key", mode="before")
    @classmethod
    def lift_secret_encryption_key_ring(cls, value: Any) -> Any:
        """把标量写法升成单元素密钥环；空值（含设成空串的 env 变量）视为未配置。

        ``MULTIRAG_CHANNELS__CONTROL__SECRET_ENCRYPTION_KEY=`` 这种「留空表示不启用」的
        写法（docker-compose 的默认状态）经 YAML 标量解析后是 ``None``，这里必须接住。
        """
        if value is None:
            return []
        if isinstance(value, str | SecretStr):
            return [value]
        return value

    @field_validator("secret_encryption_key")
    @classmethod
    def validate_secret_encryption_key(cls, value: list[SecretStr]) -> list[SecretStr]:
        """每把非空主密钥都必须是 URL-safe base64 编码的 32 字节随机值。

        空串条目直接丢弃（等价于没写），顺序保持不变——调用方依赖第 0 把是 active。
        """
        keys: list[SecretStr] = []
        for item in value:
            encoded = item.get_secret_value().strip()
            if not encoded:
                continue
            try:
                decode_channel_secret_key(encoded)
            except ChannelSecretCipherError as exc:
                raise ValueError("secret_encryption_key must be URL-safe base64") from exc
            keys.append(SecretStr(encoded))
        return keys

    @field_validator("internal_api_token")
    @classmethod
    def validate_internal_api_token(cls, value: SecretStr) -> SecretStr:
        """配置内部静态凭据时拒绝明显过短的值；空值表示内部接口关闭。"""
        token = value.get_secret_value().strip()
        if token and len(token) < 32:
            raise ValueError("internal_api_token must contain at least 32 characters")
        return SecretStr(token)


class DingTalkChannelConfig(_Section):
    """钉钉 Channel 的运行参数。

    只有调优项，没有连接凭据：钉钉只走 managed 模式（凭据按 binding 从私有接口取），
    不像飞书那样还保留一条读环境配置的 demo 路径。默认值与飞书一致——它们是队列与
    租约的通用参数，不是 provider 特性。
    """

    queue_size: PositiveInt = 100
    followup_queue_size: PositiveInt = 5
    worker_concurrency: PositiveInt = 2
    session_ttl_seconds: PositiveInt = 86400
    dedupe_ttl_seconds: PositiveInt = 86400
    max_question_chars: PositiveInt = 4000
    max_answer_chars: PositiveInt = 4000
    total_timeout_seconds: PositiveInt = 120
    leader_ttl_seconds: PositiveInt = 30
    leader_renew_seconds: PositiveInt = 10

    @model_validator(mode="after")
    def validate_lease_timing(self) -> Self:
        """续租必须早于过期，否则 leader 会在自己还活着的时候被别人抢走。"""
        if self.leader_renew_seconds >= self.leader_ttl_seconds:
            raise ValueError("leader_renew_seconds must be less than leader_ttl_seconds")
        return self


class ChannelCandidateGCConfig(_Section):
    """API 进程负责的 Canvas 私有候选清理策略。"""

    enabled: bool = True
    max_age_seconds: int = Field(default=86_400, ge=300, le=2_592_000)
    interval_seconds: int = Field(default=3_600, ge=10, le=86_400)
    batch_size: int = Field(default=100, ge=1, le=1_000)
    max_batches_per_cycle: int = Field(default=4, ge=1, le=100)
    jitter_ratio: float = Field(default=0.1, ge=0.0, le=0.5)


class ChannelExecutionConfig(_Section):
    """Channel 目标执行所需的 API 侧维护配置。"""

    candidate_gc: ChannelCandidateGCConfig = Field(default_factory=ChannelCandidateGCConfig)


class ChannelsConfig(_Section):
    """外部消息 Channel 配置。"""

    control: ChannelControlConfig = Field(default_factory=ChannelControlConfig)
    execution: ChannelExecutionConfig = Field(default_factory=ChannelExecutionConfig)
    feishu: FeishuChannelConfig = Field(default_factory=FeishuChannelConfig)
    dingtalk: DingTalkChannelConfig = Field(default_factory=DingTalkChannelConfig)

    @model_validator(mode="after")
    def validate_candidate_retention_exceeds_execution_timeout(self) -> Self:
        """GC 不得把仍可能处于硬执行时限内的候选当作孤儿。"""

        longest_execution = max(self.feishu.total_timeout_seconds, self.dingtalk.total_timeout_seconds)
        if self.execution.candidate_gc.max_age_seconds <= longest_execution:
            raise ValueError("channels.execution.candidate_gc.max_age_seconds must be greater than every provider total_timeout_seconds")
        return self


class ModelGatewayConfig(_Section):
    """model_gateway section：模型网关开关与数据面进程参数（设计见 docs/model-gateway/README.md）。"""

    # 关闭时管理路由返回 404，数据面进程拒绝启动
    enabled: bool = False
    host: str = "127.0.0.1"
    http_port: int = 9390
    # 调用方访问数据面的地址（含 /v1），显示在管理页面上；留空时由监听地址推导，监听通配地址时由页面按当前主机名补全
    public_base_url: str = ""
    # 请求体上限（字节）；超过返回 413，不转发。带图片的请求把图片以 base64 放在请求体里，
    # 默认值取 Anthropic Messages API 文档记载的 32 MB；请求体整段读入内存，调大前按并发估算占用
    max_request_bytes: int = Field(default=32 * 1024 * 1024, gt=0)
    # /v1/images/edits 的请求体上限（字节）；超过返回 413，不转发。它是 multipart 表单，图片按原始字节上传，
    # 超过 1 MiB 的文件落临时文件而不留在内存里，所以另设上限。默认 128 MiB（new-api 的 MAX_REQUEST_BODY_MB 同值），
    # 高于 OpenAI 文档记载的单张 50 MB
    max_image_request_bytes: int = Field(default=128 * 1024 * 1024, gt=0)
    # /v1/audio/transcriptions 的请求体上限（字节）；超过返回 413，不转发。录音同样按原始字节上传、落临时文件。
    # OpenAI 自己只收 25 MB 以内的文件，自部署的模型服务通常更大，所以默认值与改图相同，由上游按自己的上限拒绝
    max_audio_request_bytes: int = Field(default=128 * 1024 * 1024, gt=0)
    # 数据面进程同时保持的调用方连接数上限；超出的连接收到 503（gateway_overloaded）后被关闭。0 表示不限制。
    # Windows 例外：事件循环用 select()，一次最多 512 个套接字，超出进程会退出，所以 0 或更大的值都按 200 执行
    max_connections: int = Field(default=0, ge=0)
    connect_timeout_seconds: float = Field(default=10.0, gt=0)
    # 等待上游返回响应头的上限；非流式请求的响应头在生成结束后才到，所以要给足
    first_response_timeout_seconds: float = Field(default=600.0, gt=0)
    # 流式响应中两次数据之间的最长间隔
    stream_idle_timeout_seconds: float = Field(default=120.0, gt=0)
    # 单次请求从派发到结束的总时长上限；实时转写的一个会话也算一次请求，到点由网关结束（OpenAI 自己的上限是 60 分钟）
    total_timeout_seconds: float = Field(default=3600.0, gt=0)
    # 一个名字有多个部署时，一次请求在失败后最多再换几个部署重试（LiteLLM 的 num_retries）；0 表示不重试
    num_retries: int = Field(default=2, ge=0, le=10)
    # 部署失败后暂停接收流量的秒数（LiteLLM 的 cooldown_time）；0 表示不冷却
    cooldown_time_seconds: float = Field(default=5.0, ge=0)
    # 一个名字有多个部署时，同一个会话的请求优先交给上次应答它的那个部署，上游的提示缓存才接得上；
    # 这是会话在最后一次应答之后被记住的秒数（3600 覆盖各家最长的缓存有效期），0 表示关闭
    session_affinity_seconds: float = Field(default=3600.0, ge=0)
    # 启动时预先加载 /v1/messages（Anthropic 协议）用的 LiteLLM 转换器；关掉后第一次调用会多等几秒
    messages_api_warm_up: bool = True
    # 每隔多少小时从 price_map_url 拉取一次 LiteLLM 价格表；0 表示不拉取，只用随 litellm 依赖安装的那份。
    # 这是一个对外网络请求：无法访问外网的环境设为 0，或把 price_map_url 指向内部镜像或本机文件。拉取失败不影响现有价格
    price_map_refresh_hours: float = Field(default=24.0, ge=0)
    # 价格表的地址（http/https 或本机文件路径）；留空用 LiteLLM 仓库里的那份
    price_map_url: str = ""
    # Codex 启动时向 /codex/v1/models 要模型目录，目录里每个模型都必须带该版本 Codex 自己的提示词，否则 Codex 整份拒收。
    # 网关按客户端报上来的版本从这里读 prompt.md 和 models.json（{version}、{file} 会被替换），每个版本读一次，只放在内存里。
    # 这是一个对外网络请求：访问不了 GitHub 的环境可以指向内部镜像或本机目录；留空则不提供目录，Codex 按"未知模型"的默认值运行
    codex_release_files_url: str = "https://raw.githubusercontent.com/openai/codex/rust-v{version}/codex-rs/models-manager/{file}"
    # 后台健康检查的间隔秒数（300 是 LiteLLM 的默认间隔）；0 表示不检查。
    # 每轮对每个可调用的模型发一次最小的真实请求（max_tokens=1），会产生少量上游费用
    health_check_interval_seconds: float = Field(default=300.0, ge=0)
    # 一次探测等待上游的上限
    health_check_timeout_seconds: float = Field(default=60.0, gt=0)
    # 限额计数和冷却状态放在哪里：memory 只在本进程内，多个数据面进程各算各的、重启清空；
    # redis 用 redis 配置段的实例，多进程共享。Redis 不可用时自动退回本进程计数
    state_store: Literal["memory", "redis"] = "redis"
    # 调用记录保留天数；0 表示不清理。月度配额和 30 天概览的环比都从调用记录里读，所以最少 62 天
    log_retention_days: int = Field(default=0, ge=0)
    # 两次清理之间的间隔
    log_cleanup_interval_seconds: float = Field(default=86400.0, gt=0)

    @field_validator("log_retention_days")
    @classmethod
    def _retention_covers_quota_and_overview(cls, value: int) -> int:
        if 0 < value < 62:
            raise ValueError("log_retention_days must be 0 (keep everything) or at least 62")
        return value


# ---------------------------------------------------------------------------
# 根模型
# ---------------------------------------------------------------------------


class SkillUseConfig(_Section):
    """Interactive skill use is independent of upload, indexing and read-only MCP."""

    discovery: frozenset[str] = frozenset()
    activation: frozenset[str] = frozenset()
    suggest: frozenset[str] = frozenset()
    imports: frozenset[str] = frozenset()
    repair: frozenset[str] = frozenset()
    knowledge: frozenset[str] = frozenset()
    # Separate opt-in for the local, operator-pinned Studio media evaluator. No Docker access here.
    render: frozenset[str] = frozenset()
    render_socket: str = ""
    render_image: str = ""


class StudioRig(BaseModel):
    """An operator-curated humanoid asset grant. No paths or code in the project document."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, max_length=32)
    owner_id: str = Field(min_length=1, max_length=32)
    projects: frozenset[str] = Field(min_length=1)
    spaces: frozenset[str] = Field(min_length=1)
    rig: str = Field(pattern=r"^[a-z][a-z0-9-]{0,47}/[1-9][0-9]{0,5}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prefix: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,20}$")
    probe: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,30}$")


class CreativeStudioConfig(_Section):
    """Studio is independent of legacy drawing flags. Planning has its own opt-in."""

    enabled: frozenset[str] = frozenset()
    planner: frozenset[str] = frozenset()
    production: frozenset[str] = frozenset()
    collaboration: frozenset[str] = frozenset()
    skills: frozenset[str] = frozenset()
    director: frozenset[str] = frozenset()
    sequence: frozenset[str] = frozenset()

    # A grant scopes approved rig bytes and existing Skill Asset spaces to one Studio owner.
    blender: frozenset[str] = frozenset()
    blender_root: str = ""
    blender_rigs: tuple[StudioRig, ...] = ()

    # Opaque registration id -> operator-verified operations on this instance.
    # Local extraction, camera moves and layout proofs need no provider grant.
    trial_models: dict[str, frozenset[str]] = Field(default_factory=dict)

    @field_validator("enabled", "planner", "production", "collaboration", "skills", "director", "sequence", "blender", mode="before")
    @classmethod
    def parse_tenants(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return [] if value is None else value


class ImageArtworkConfig(_Section):
    """Per-tenant rollout. Empty lists disable each stage by default."""

    read: frozenset[str] = frozenset()
    write: frozenset[str] = frozenset()
    render: frozenset[str] = frozenset()
    layouts: frozenset[str] = frozenset()
    templates: frozenset[str] = frozenset()
    series: frozenset[str] = frozenset()
    project_assets: frozenset[str] = frozenset()
    background: frozenset[str] = frozenset()

    edits: frozenset[str] = frozenset()

    @field_validator("read", "write", "render", "layouts", "templates", "series", "project_assets", "background", "edits", mode="before")
    @classmethod
    def parse_tenants(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value


class RunActionConfig(BaseModel):
    """What the receiver of an action promises. See ``api.run_platform.tools.Action``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    lookup: str = Field(min_length=1)
    reference: str = Field(min_length=1)
    key: tuple[str, ...] = ()
    key_argument: str = ""
    refusals: frozenset[str] = frozenset()
    idempotent_seconds: PositiveInt | None = None
    # There is no way to leave the confirmation out.
    approval: Literal[True]

    @model_validator(mode="after")
    def one_kind_of_key(self) -> Self:
        if bool(self.key) == bool(self.key_argument):
            raise ValueError("an action needs either key or key_argument")
        return self


class RunToolConfig(BaseModel):
    """One tool that a reliable run may use. With ``action`` it changes something outside, and nothing else may call it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    server_id: str = Field(min_length=1)
    url: str
    tool: str = Field(min_length=1)
    action: RunActionConfig | None = None

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        service_address(value)
        return value

    @property
    def address(self) -> str:
        return service_address(self.url)


class RunPlatformConfig(_Section):
    """The pilot of reliable runs, disabled by default. Every process of it reads this section."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    generation: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,32}$")
    active_key_id: str = Field(default="", pattern=r"^[A-Za-z0-9_-]{0,32}$")
    keyring: dict[str, SecretStr] = Field(default_factory=dict)
    # Who may start a run. An empty list lets the accepted ones finish.
    agents: frozenset[str] = frozenset()
    # Also in force while the pilot is disabled, because it keeps everyone else away from the actions.
    tools: tuple[RunToolConfig, ...] = ()

    @field_validator("agents", "tools", mode="before")
    @classmethod
    def blank_list(cls, value: Any) -> Any:
        return () if value in (None, "") else value

    @field_validator("keyring", mode="before")
    @classmethod
    def blank_ring(cls, value: Any) -> Any:
        return {} if value in (None, "") else value

    @field_validator("keyring")
    @classmethod
    def check_keyring(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        if len({_decode_identity_hmac_key(secret.get_secret_value()) for secret in value.values()}) != len(value):
            raise ValueError("keyring must not repeat a key")
        return value

    @model_validator(mode="after")
    def check_complete(self) -> Self:
        if len({(tool.server_id, tool.tool) for tool in self.tools}) != len(self.tools):
            raise ValueError("a tool is declared twice")
        if self.enabled and not (self.generation and self.active_key_id in self.keyring):
            raise ValueError("an enabled run_platform needs generation, active_key_id and its key")
        return self

    def secrets(self) -> dict[str, bytes]:
        return {name: _decode_identity_hmac_key(secret.get_secret_value()) for name, secret in self.keyring.items()}

    def reserves(self, server_id: str, url: str, tool: str) -> bool:
        """Whether only a reliable run may call this tool. The same server under another ID or name of itself counts."""
        actions = [declared for declared in self.tools if declared.action is not None and declared.tool == tool]
        if not actions:
            return False
        if any(declared.server_id == server_id for declared in actions):
            return True
        try:
            address = service_address(url)
        except ValueError:
            # Nothing can be sent there either.
            return False
        return any(declared.address == address for declared in actions)


class AppConfig(BaseModel):
    """service_conf.yaml（含 local 覆盖与 env 覆盖）的类型化视图。"""

    model_config = ConfigDict(extra="allow", hide_input_in_errors=True)

    multirag: ServerConfig = ServerConfig()
    admin: ServerConfig = ServerConfig()
    postgresql: PostgresConfig = PostgresConfig()
    vastbase: VastbaseConfig = VastbaseConfig()
    redis: RedisConfig = RedisConfig()
    clickhouse: ClickHouseConfig = ClickHouseConfig()
    minio: MinioConfig = MinioConfig()
    s3: S3LikeConfig = S3LikeConfig()
    oss: S3LikeConfig = S3LikeConfig()
    azure: AzureConfig = AzureConfig()
    gcs: GcsConfig = GcsConfig()
    opendal: SchemeConfig = SchemeConfig()
    es: EsLikeConfig = EsLikeConfig()
    os: EsLikeConfig = EsLikeConfig()
    milvus: MilvusConfig = MilvusConfig()
    infinity: InfinityConfig = InfinityConfig()
    serenedb: SereneDBConfig = SereneDBConfig()
    oceanbase: SchemeConfig = SchemeConfig()
    seekdb: SchemeConfig = SchemeConfig()
    user_default_llm: UserDefaultLLMConfig = UserDefaultLLMConfig()
    oauth: dict[str, Any] = {}
    authentication: AuthenticationConfig = AuthenticationConfig()
    browser_fetch: BrowserFetchConfig = BrowserFetchConfig()
    smtp: SmtpConfig = SmtpConfig()
    task_executor: TaskExecutorConfig = TaskExecutorConfig()
    log: LogConfig = LogConfig()
    observability: ObservabilityConfig = ObservabilityConfig()
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    identity: IdentityConfig = Field(default_factory=IdentityConfig)
    model_gateway: ModelGatewayConfig = Field(default_factory=ModelGatewayConfig)
    image_artwork: ImageArtworkConfig = Field(default_factory=ImageArtworkConfig)
    skill_use: SkillUseConfig = Field(default_factory=SkillUseConfig)
    creative_studio: CreativeStudioConfig = Field(default_factory=CreativeStudioConfig)
    mcp_outbound: McpOutboundConfig = Field(default_factory=McpOutboundConfig)
    run_platform: RunPlatformConfig = Field(default_factory=RunPlatformConfig)

    _raw: dict[str, Any] = PrivateAttr(default_factory=dict)

    @property
    def raw(self) -> dict[str, Any]:
        """合并+env 覆盖后的原始 dict（get_base_config 兼容层使用）。"""
        return self._raw

    def get_section(self, name: str, default: Any = None) -> Any:
        """未建模 section 的原样访问（等价 get_base_config，不含其 env 名回退）。"""
        return self._raw.get(name, default)


# ---------------------------------------------------------------------------
# 加载器
# ---------------------------------------------------------------------------


def _resolve_serenedb(merged: dict[str, Any]) -> None:
    if os.environ.get("DOC_ENGINE", "").strip().lower() != "serenedb" or os.environ.get("SERENEDB_DSN"):
        # A complete DSN belongs to the driver. Do not retain it or merge in
        # credentials from a previously configured document store.
        merged.pop("serenedb", None)
        return
    section = merged.setdefault("serenedb", {})
    if not isinstance(section, dict):
        raise AppConfigError("Invalid serenedb configuration section")
    for field in SereneDBConfig.model_fields:
        value = os.environ.get("SERENEDB_" + field.upper().replace("_", ""))
        if value or (field == "password" and value is not None):
            section[field] = value


def _apply_decryption(merged: dict[str, Any]) -> None:
    """解密连接密码，让读取方直接可用（未启用 encrypt_password 时为恒等变换）。

    merged 是独立副本：旧路径的 decrypt_database_config 解密的是 CONFIGS，两边各解一次。
    """
    for name in ("minio", "postgresql", "redis", "serenedb"):
        section = merged.get(name)
        if isinstance(section, dict) and "password" in section:
            section["password"] = decrypt_database_password(section["password"])


def load_app_config(conf_name: str = SERVICE_CONF) -> AppConfig:
    """完整加载一次配置（不走缓存；常规入口用 get_app_config）。"""
    if "REGISTER_ENABLED" in os.environ:
        raise AppConfigError("REGISTER_ENABLED has been removed. Set ENABLE_REGISTER instead.")
    merged: dict[str, Any] = copy.deepcopy(read_config(conf_name))
    _resolve_serenedb(merged)
    _apply_decryption(merged)
    try:
        config = AppConfig.model_validate(merged)
    except ValidationError as exc:
        paths = "; ".join(".".join(str(p) for p in err["loc"]) + f" ← {err['msg']}" for err in exc.errors(include_input=False, include_context=False))
        error = AppConfigError(f"service_conf 配置校验失败（检查 yaml/local/外部覆盖/MULTIRAG_* 环境变量）: {paths}")
    else:
        config._raw = merged
        return config

    # Raise after leaving the ``except`` suite: the raw ValidationError is not
    # retained as either __cause__ or __context__, so traceback renderers and
    # error reporters cannot recover secret configuration input from the chain.
    raise error


@lru_cache(maxsize=1)
def get_app_config() -> AppConfig:
    """进程级配置单例（配置视为不可变；测试用 reset_app_config 重置）。"""
    return load_app_config()


@lru_cache(maxsize=1)
def _factory_catalog(path: str, revision: tuple[int, int, int]) -> list[dict[str, Any]]:
    # Do not cache a partial write or a failed read. A later request can recover.
    with open(path, encoding="utf-8") as source:
        rows = json.load(source)["factory_llm_infos"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in rows):
        raise ValueError("Invalid model catalog")
    return rows


def get_factory_llm_infos() -> list[dict[str, Any]]:
    """Cache the current file revision in each process, including after atomic replacement."""
    path = os.path.join(get_project_base_directory(), "configs", "llm_factories.json")
    try:
        stat = os.stat(path)
        return _factory_catalog(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
    except (OSError, ValueError, KeyError, TypeError):
        return []


def reset_app_config() -> None:
    """清空配置缓存（仅测试/热重载场景使用）。"""
    get_app_config.cache_clear()
    _factory_catalog.cache_clear()
