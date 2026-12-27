import copy
import importlib
import ipaddress
import logging
import os
import stat
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from filelock import FileLock
from ruamel.yaml import YAML
from yaml import YAMLError, safe_load

from common.constants import SERVICE_CONF
from common.file_utils import get_project_base_directory

ENV_PREFIX = "MULTIRAG_"
EXTERNAL_CONFIG_OVERLAY_ENV = "MULTIRAG_CONFIG_OVERLAY_FILE"
_MAX_EXTERNAL_CONFIG_BYTES = 1_048_576


def _effective_user_id() -> int:
    getter = getattr(os, "geteuid", None)
    if getter is None:
        raise ValueError("external config overlay ownership cannot be verified")
    return int(getter())


def _load_external_config_overlay() -> dict[str, Any]:
    """Load one deployment-owned service config overlay without following links.

    The overlay may contain credentials, so POSIX deployments must give it to
    the current process owner only (0400/0600).  Reading through an already
    validated descriptor avoids a path replacement between validation and
    parsing.  Error messages deliberately omit both the path and file content.
    """

    configured_path = os.environ.get(EXTERNAL_CONFIG_OVERLAY_ENV)
    if configured_path is None:
        return {}
    if not configured_path or configured_path != configured_path.strip():
        raise ValueError("external config overlay path must be a canonical absolute path")

    path = Path(configured_path)
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("external config overlay path must be an absolute regular non-symlink file")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise ValueError("external config overlay is unavailable") from None

    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0 or metadata.st_size > _MAX_EXTERNAL_CONFIG_BYTES:
            raise ValueError("external config overlay must be a non-empty regular file no larger than 1 MiB")
        if os.name != "nt":
            mode = stat.S_IMODE(metadata.st_mode)
            if mode not in {0o400, 0o600} or metadata.st_uid != _effective_user_id():
                raise ValueError("external config overlay must be owned by the process user with mode 0400 or 0600")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(_MAX_EXTERNAL_CONFIG_BYTES + 1)
        if len(raw) > _MAX_EXTERNAL_CONFIG_BYTES:
            raise ValueError("external config overlay must be a non-empty regular file no larger than 1 MiB")
    except ValueError:
        raise
    except OSError:
        raise ValueError("external config overlay is unavailable") from None
    finally:
        os.close(descriptor)

    try:
        yaml = YAML(typ="safe", pure=True)
        overlay = yaml.load(raw.decode("utf-8"))
    except Exception:
        raise ValueError("external config overlay is invalid YAML") from None

    if not isinstance(overlay, dict):
        raise ValueError("external config overlay must contain a mapping")
    return overlay


def load_yaml_conf(conf_path):
    if not os.path.isabs(conf_path):
        conf_path = os.path.join(get_project_base_directory(), conf_path)
    try:
        with open(conf_path, encoding="utf-8") as f:
            yaml = YAML(typ="safe", pure=True)
            return yaml.load(f)
    except Exception as e:
        raise OSError(f"loading yaml file config from {conf_path} failed:", e)


def rewrite_yaml_conf(conf_path, config):
    if not os.path.isabs(conf_path):
        conf_path = os.path.join(get_project_base_directory(), conf_path)
    try:
        with open(conf_path, "w", encoding="utf-8") as f:
            yaml = YAML(typ="safe")
            yaml.dump(config, f)
    except Exception as e:
        raise OSError(f"rewrite yaml file config {conf_path} failed:", e)


def conf_realpath(conf_name):
    conf_path = f"configs/{conf_name}"
    return os.path.join(get_project_base_directory(), conf_path)


def _coerce_env_value(value: str) -> Any:
    """env 值按 YAML 标量解析（'8123'→int、'true'→bool、'{a: 1}'→dict），失败保留原串。"""
    try:
        return safe_load(value)
    except YAMLError:
        return value


def _minio_endpoint(address: str, configured: str) -> str:
    if any(char.isspace() or char in "/?#@" for char in address) or (address.endswith(":") and address.count(":") == 1):
        raise ValueError("Invalid MINIO_HOST")
    if address.count(":") > 1 and not address.startswith("["):
        address = f"[{ipaddress.IPv6Address(address)}]"
    endpoint = urlsplit("//" + address)
    if not endpoint.hostname or endpoint.port == 0:
        raise ValueError("Invalid MINIO_HOST")
    if endpoint.port is not None:
        return address
    port = urlsplit("//" + configured).port or 9000
    return f"{address}:{port}"


def _apply_env_overlay(merged: dict[str, Any]) -> None:
    """把 MULTIRAG_<SECTION>__<FIELD>[__<SUBFIELD>...] 环境变量写入合并配置。

    - >=32 字符的 ``MULTIRAG_SECRET_KEY`` 映射到 ``multirag.secret_key``；
      标准双下划线变量优先，短历史占位别名不覆盖有效 YAML 密钥；
    - ``INFINITY_POOL_MAX_SIZE`` 作为上游兼容别名，映射到
      ``infinity.pool_max_size``；标准 MULTIRAG 变量优先级更高；
    - 至少要有一层 '__'（裸 MULTIRAG_X 不视为配置覆盖，避免误伤无关变量）；
    - 中间路径不存在时自动建 dict；中间路径撞上非 dict 值则覆盖为 dict。
    """
    legacy_secret_key = os.environ.get("MULTIRAG_SECRET_KEY")
    if legacy_secret_key is not None and len(legacy_secret_key) >= 32:
        multirag_config = merged.get("multirag")
        if not isinstance(multirag_config, dict):
            multirag_config = {}
            merged["multirag"] = multirag_config
        multirag_config["secret_key"] = legacy_secret_key

    address = os.environ.get("MINIO_HOST", "").strip()
    if address and "MULTIRAG_MINIO__HOST" not in os.environ:
        storage = merged.setdefault("minio", {})
        storage["host"] = _minio_endpoint(address, storage.get("host") or "")

    legacy_pool_max_size = os.environ.get("INFINITY_POOL_MAX_SIZE")
    if legacy_pool_max_size is not None:
        infinity_config = merged.get("infinity")
        if not isinstance(infinity_config, dict):
            infinity_config = {}
            merged["infinity"] = infinity_config
        infinity_config["pool_max_size"] = _coerce_env_value(legacy_pool_max_size)

    for env_key, env_value in os.environ.items():
        if not env_key.startswith(ENV_PREFIX):
            continue
        path = env_key[len(ENV_PREFIX) :].lower().split("__")
        if len(path) < 2 or not all(path):
            continue
        node = merged
        for part in path[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = {}
                node[part] = child
            node = child
        # Keep credential strings opaque even when they resemble YAML scalars.
        if path == ["multirag", "secret_key"]:
            value = env_value or None
        elif path == ["clickhouse", "password"]:
            value = env_value
        else:
            value = _coerce_env_value(env_value)
        # The engine falls back to the default database without a name, so an unset shell variable would select the live one.
        if path == ["postgresql", "dbname"] and not str(value or "").strip():
            raise ValueError("MULTIRAG_POSTGRESQL__DBNAME must name a database")
        node[path[-1]] = value


def read_config(conf_name=SERVICE_CONF):
    local_config = {}
    local_path = conf_realpath(f"local.{conf_name}")

    # load local config file
    if os.path.exists(local_path):
        local_config = load_yaml_conf(local_path)
        if not isinstance(local_config, dict):
            raise ValueError(f'Invalid config file: "{local_path}".')

    global_config_path = conf_realpath(conf_name)
    global_config = load_yaml_conf(global_config_path)

    if not isinstance(global_config, dict):
        raise ValueError(f'Invalid config file: "{global_config_path}".')

    global_config.update(local_config)
    if conf_name == SERVICE_CONF:
        global_config.update(_load_external_config_overlay())
        _apply_env_overlay(global_config)
    return global_config


CONFIGS = read_config()


def _mask_sensitive_fields(config: Any, _already_copied: bool = False) -> Any:
    """递归处理配置字典，将敏感字段替换为 *

    Args:
        config: 配置字典
        _already_copied: 内部参数，标识是否已经深拷贝过
    """
    if not isinstance(config, dict):
        return config

    # 只在最外层执行一次深拷贝，避免重复拷贝
    if not _already_copied:
        config = copy.deepcopy(config)

    # 定义需要脱敏的字段列表
    sensitive_fields = {
        "password",
        "api_key",
        "api_token",
        "access_key",
        "secret_key",
        "secret",
        "app_secret",
        "agent_api_token",
        "internal_api_token",
        "secret_encryption_key",
        "sas_token",
        "client_secret",
        "http_secret_key",
        "private_key_file",
        "hmac_keyring",
        "payload_encryption_keys",
    }

    for key, value in config.items():
        # 敏感容器必须先按父键整体替换；否则 keyring 中任意 key id
        # 都会绕过逐字段名称匹配。
        if str(key).lower() in sensitive_fields:
            config[key] = "*" * 8
        # 如果值是字典，递归处理（传入 True 表示已经拷贝过）
        elif isinstance(value, dict):
            config[key] = _mask_sensitive_fields(value, _already_copied=True)

    return config


def show_configs() -> None:
    """仅记录配置来源和节数，避免将列表、自由文本或新供应商字段中的凭据写入日志。"""
    logging.info("Loaded %d configuration sections from %s", len(CONFIGS), conf_realpath(SERVICE_CONF))


def get_base_config(key, default=None):
    if key is None:
        return None
    if default is None:
        default = os.environ.get(key.upper())
    return CONFIGS.get(key, default)


def decrypt_database_password(password):
    encrypt_password = get_base_config("encrypt_password", False)
    encrypt_module = get_base_config("encrypt_module", False)
    private_key = get_base_config("private_key", None)

    if not password or not encrypt_password:
        return password

    if not private_key:
        raise ValueError("No private key")

    module_fun = encrypt_module.split("#")
    pwdecrypt_fun = getattr(importlib.import_module(module_fun[0]), module_fun[1])

    return pwdecrypt_fun(private_key, password)


def decrypt_database_config(database=None, passwd_key="password", name="database"):
    if not database:
        database = get_base_config(name, {})

    database[passwd_key] = decrypt_database_password(database[passwd_key])
    return database


def update_config(key, value, conf_name=SERVICE_CONF):
    conf_path = conf_realpath(conf_name=conf_name)
    if not os.path.isabs(conf_path):
        conf_path = os.path.join(get_project_base_directory(), conf_path)

    with FileLock(os.path.join(os.path.dirname(conf_path), ".lock")):
        config = load_yaml_conf(conf_path=conf_path) or {}
        config[key] = value
        rewrite_yaml_conf(conf_path=conf_path, config=config)
