import gzip
import json
import logging
import os
import os.path
import re
import shutil
import threading
import time
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from common.file_utils import get_project_base_directory
from common.log_ctx import ContextInjectFilter

_log_lock = threading.RLock()
initialized_root_logger = False
pkg_levels: dict[str, str] = {}  # 提为模块级，以支持运行时动态修改

# ---------------------------------------------------------------------------
# 脱敏（方案 §8-3 硬验收）：曾在 logs/ 实测发现 330 处密钥被原文打印。
# filter 挂根 logger 的全部 handler、无条件启用（与 JSON/plain 格式无关）。
# ---------------------------------------------------------------------------

_URL_QUERY = re.compile(r"""(/[^?\s'"<>]*)\?[^\s'"<>]*""")
_URL_CREDENTIALS = re.compile(r"""(://)[^/\s'"<>]*@""")
# A whole `{name}` segment is a route template from the access log, not a value:
# clients percent-encode braces, so a real token never arrives in that shape.
_TOKEN_PATH = re.compile(r"(/tokens/)(?!\{[^/{}\s]+\}(?:[/\s?'\"]|$))[^/\s?'\"]+", re.IGNORECASE)
_MASK_KEEP = 4  # 掩码保留前缀长度

# k=v / k: v / "k": "v" 形态；键名**包含**密钥词干即掩码其值（宁可过掩不可漏掩：
# 覆盖 api_key/secret_key/aes_key_hex/access_token 等任意组合命名）
_KV_PATTERN = re.compile(
    r"""(?P<prefix>['"]?[A-Za-z0-9_\-]*(?:key|token|password|passwd|pwd|secret|authorization)[A-Za-z0-9_\-]*['"]?\s*[:=]\s*['"]?)(?P<value>[^'",;\s}\]]+)""",
    re.IGNORECASE,
)
# Bearer/Basic 凭据
_BEARER_PATTERN = re.compile(r"(?P<prefix>\b(?:Bearer|Basic)\s+)(?P<value>[A-Za-z0-9\-._~+/=]+)", re.IGNORECASE)
# 常见裸值形态：sk- 前缀 key（OpenAI/DashScope 等）
_BARE_KEY_PATTERN = re.compile(r"(?P<prefix>\bsk-)(?P<value>[A-Za-z0-9\-_]{12,})")

# 快速预筛：消息不含任何敏感线索时跳过正则，控日志热路径开销
_HINT_PATTERN = re.compile(r"key|token|password|passwd|pwd|secret|authorization|bearer|basic\s|sk-|group_?id", re.IGNORECASE)
_GROUP_ID_PATTERN = re.compile(r"""(?P<prefix>\bgroup_?id['"]?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^'",;&\s}\]]+)""", re.IGNORECASE)


def _mask_value(value: str) -> str:
    return value[:_MASK_KEEP] + "***" if len(value) > _MASK_KEEP else "***"


def sanitize_message(message: str) -> str:
    """对密钥形态内容统一掩码（保留前 4 字符便于比对排查）。

    Bearer/Basic 必须先于 KV 处理：否则 ``Authorization: Bearer xxx`` 会被
    KV 规则把 "Bearer" 当作值掩掉，真正的凭据反而漏网。
    """
    if "/" in message:
        if "?" in message:
            message = _URL_QUERY.sub(r"\1?***", message)
        if "@" in message:
            message = _URL_CREDENTIALS.sub(r"\1***@", message)
        message = _TOKEN_PATH.sub(r"\1***", message)
    if not _HINT_PATTERN.search(message):
        return message
    message = _BEARER_PATTERN.sub(lambda m: m.group("prefix") + _mask_value(m.group("value")), message)
    message = _KV_PATTERN.sub(lambda m: m.group("prefix") + _mask_value(m.group("value")), message)
    message = _BARE_KEY_PATTERN.sub(lambda m: m.group("prefix") + _mask_value(m.group("value")), message)
    message = _GROUP_ID_PATTERN.sub(lambda m: m.group("prefix") + "***", message)
    return message


class SecretMaskingFilter(logging.Filter):
    """在格式化之前把合成后的消息脱敏（record.msg 替换、args 清空）。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            # logging.handleError otherwise prints the unformatted message and arguments.
            message = "<log formatting failed>"
            record.msg = message
            record.args = ()
        if record.exc_text:
            record.exc_text = sanitize_message(record.exc_text)
        sanitized = sanitize_message(message)
        if sanitized != message or record.args:
            record.msg = sanitized
            record.args = ()
        return True


class LogFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds")

    def formatException(self, ei: Any) -> str:
        return sanitize_message(super().formatException(ei))


class JsonFormatter(LogFormatter):
    """结构化 JSON 行日志：固定字段 + 日志上下文（request_id/tenant_id/doc_id）。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "process": record.process,
            "message": record.getMessage(),
        }
        for field in ("request_id", "tenant_id", "doc_id"):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


class _RotatingLog(RotatingFileHandler):
    """按文件大小轮转，并在启动和每次轮转后淘汰过期备份。"""

    def __init__(self, path: str, *, size: int, backups: int, age: int, compress: bool) -> None:
        self._age_seconds = age * 86400
        super().__init__(path, maxBytes=size * 1024 * 1024, backupCount=backups, encoding="utf-8")
        if compress:
            self.namer = lambda name: name + ".gz"
            self.rotator = self._gzip
        try:
            self._expire()
        except OSError:
            self.close()
            raise

    @staticmethod
    def _gzip(source: str, destination: str) -> None:
        # Keep the source until the entire compressed stream has been closed.
        with open(source, "rb") as src, gzip.open(destination, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.remove(source)

    def _expire(self) -> None:
        base = Path(self.baseFilename)
        cutoff = time.time() - self._age_seconds
        pattern = re.compile(re.escape(base.name) + r"\.(\d+)(?:\.gz)?")
        backups = [path for path in base.parent.iterdir() if pattern.fullmatch(path.name) and path.is_file()]
        # Count both file extensions when compression has changed across restarts.
        for index, path in enumerate(sorted(backups, key=lambda file: file.stat().st_mtime_ns, reverse=True)):
            if index >= self.backupCount or path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)

    def doRollover(self) -> None:
        super().doRollover()
        self._expire()


def init_root_logger(logfile_basename: str, log_format: str = "%(asctime)-15s %(levelname)-8s %(process)d %(message)s") -> None:
    global initialized_root_logger
    with _log_lock:
        if initialized_root_logger:
            return
        from common.app_config import get_app_config

        config = get_app_config()
        rotation = config.log
        formatter = LogFormatter(log_format) if config.observability.log_format.lower() == "plain" else JsonFormatter()
        path = os.path.abspath(os.path.join(get_project_base_directory(), "logs", f"{logfile_basename}.log"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        file_handler = _RotatingLog(path, size=rotation.max_size or 100, backups=rotation.max_backups or 10, age=rotation.max_age or 30, compress=rotation.compress)
        stream_handler = logging.StreamHandler()
        for handler in (file_handler, stream_handler):
            handler.setFormatter(formatter)
            handler.addFilter(ContextInjectFilter())
            handler.addFilter(SecretMaskingFilter())

        # Publish the handlers only after the file was opened successfully.
        logger = logging.getLogger()
        logger.handlers[:] = [file_handler, stream_handler]
        logging.captureWarnings(True)
        for item in os.environ.get("LOG_LEVELS", "").split(","):
            name, sep, value = item.partition("=")
            if sep and name.strip():
                level = logging.getLevelName(value.strip().upper())
                pkg_levels[name.strip()] = logging.getLevelName(level if isinstance(level, int) else logging.INFO)
        pkg_levels.setdefault("sqlalchemy", "WARNING")
        pkg_levels.setdefault("pdfminer", "WARNING")
        pkg_levels.setdefault("root", "INFO")
        for name, value in pkg_levels.items():
            logging.getLogger(name).setLevel(value)
        initialized_root_logger = True
        logger.info("%s log path: %s, log levels: %s", logfile_basename, path, pkg_levels)


def set_log_level(pkg_name: str, level: str) -> bool:
    """运行时设置指定包的日志级别，成功返回 True。"""
    level_value = logging.getLevelName(level.strip().upper())
    if not isinstance(level_value, int) or not pkg_name.strip():
        return False
    with _log_lock:
        logging.getLogger(pkg_name).setLevel(level_value)
        pkg_levels[pkg_name] = logging.getLevelName(level_value)
    return True


def get_log_levels() -> dict[str, str]:
    """获取所有包的当前日志级别。"""
    with _log_lock:
        return dict(pkg_levels)


def log_exception(e, *args):
    logging.exception(e)
    for a in args:
        try:
            text = a.text
        except Exception:
            text = None
        if text is not None:
            logging.error(text)
            raise Exception(text)
        logging.error(str(a))
    raise e
