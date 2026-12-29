import logging
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from common.app_config import ClickHouseConfig, ObservabilityConfig, is_service_host
from common.config_utils import read_config


class BaseConfig(BaseModel):
    """基础配置模型"""

    id: int
    name: str
    host: str
    port: int
    service_type: str
    detail_func_name: str

    model_config = ConfigDict(from_attributes=True)

    def public_config(self) -> dict[str, Any]:
        """Only operator-facing settings may leave the process."""
        row: dict[str, Any] = {
            "id": self.id,
            "name": self.name,
            "host": self.host if is_service_host(self.host) else "-",
            "port": self.port if 0 < self.port <= 65535 else 0,
            "service_type": self.service_type,
        }
        extra = {key: getattr(self, key) for key in ("meta_type", "retrieval_type", "mq_type", "message_queue_type", "store_type") if hasattr(self, key)}
        if isinstance(self, RedisConfig):
            extra["database"] = self.database
        if extra:
            row["extra"] = extra
        return row


class ServiceConfigs:
    configs: list[BaseConfig] | None = None

    def snapshot(self) -> tuple[BaseConfig, ...]:
        current = self.configs
        if current is None:
            raise RuntimeError("Service configuration unavailable")
        return tuple(current)


SERVICE_CONFIGS = ServiceConfigs()


class ServiceType(Enum):
    """服务类型枚举"""

    METADATA = "metadata"
    RETRIEVAL = "retrieval"
    CACHE = "cache"
    MESSAGE_QUEUE = "message_queue"
    MULTIRAG_SERVER = "multirag_server"
    TASK_EXECUTOR = "task_executor"
    FILE_STORE = "file_store"
    OLAP = "olap"
    TRACING = "tracing"


class TracingServiceConfig(BaseConfig):
    secure: bool = Field(exclude=True, repr=False)


class ClickHouseServiceConfig(BaseConfig):
    connection: ClickHouseConfig = Field(exclude=True, repr=False)


class MetaConfig(BaseConfig):
    """元数据配置"""

    meta_type: str


class MySQLConfig(MetaConfig):
    """MySQL 配置"""

    username: str = Field(exclude=True, repr=False)
    password: str = Field(exclude=True, repr=False)


class PostgreSQLConfig(MetaConfig):
    """PostgreSQL 配置"""

    username: str = Field(exclude=True, repr=False)
    password: str = Field(exclude=True, repr=False)
    dbname: str = Field(exclude=True, repr=False)
    max_connections: int | None = None
    stale_timeout: int | None = None


class RetrievalConfig(BaseConfig):
    """检索服务配置"""

    retrieval_type: str


class MilvusConfig(RetrievalConfig):
    """Milvus 配置"""

    username: str | None = Field(default=None, exclude=True, repr=False)
    password: str | None = Field(default=None, exclude=True, repr=False)
    db_name: str | None = Field(default=None, exclude=True, repr=False)
    token: str | None = Field(default=None, exclude=True, repr=False)
    timeout: int | None = None


class InfinityConfig(RetrievalConfig):
    """Infinity 配置"""

    db_name: str = Field(exclude=True, repr=False)


class VastBaseConfig(RetrievalConfig):
    """VastBase 配置"""

    database: str = Field(exclude=True, repr=False)
    user: str = Field(exclude=True, repr=False)
    password: str | None = Field(default=None, exclude=True, repr=False)
    db_schema: str | None = Field(default=None, exclude=True, repr=False)
    max_connections: int | None = None


class ElasticsearchConfig(RetrievalConfig):
    """Elasticsearch 配置"""

    username: str = Field(exclude=True, repr=False)
    password: str = Field(exclude=True, repr=False)


class MessageQueueConfig(BaseConfig):
    """消息队列配置"""

    mq_type: str


class RedisConfig(BaseConfig):
    """Redis 配置"""

    database: int
    password: str | None = Field(default=None, exclude=True, repr=False)


class RabbitMQConfig(MessageQueueConfig):
    """RabbitMQ 配置"""


class MultiRAGServerConfig(BaseConfig):
    """MultiRAG 服务器配置"""

    secret_key: str | None = Field(default=None, exclude=True, repr=False)
    admin_require_superuser: bool | None = None


class TaskExecutorConfig(BaseConfig):
    """任务执行器配置"""

    message_queue_type: str


class FileStoreConfig(BaseConfig):
    """文件存储配置"""

    store_type: str


class MinioConfig(FileStoreConfig):
    """Minio 配置"""

    user: str = Field(exclude=True, repr=False)
    password: str = Field(exclude=True, repr=False)
    region: str | None = None
    workflow_bucket: str | None = Field(default=None, exclude=True, repr=False)


def _s3_service_address(endpoint: Any) -> tuple[str, int]:
    """Never expose unparsed input in the public service inventory."""
    if endpoint is None or endpoint == "":
        return "s3.amazonaws.com", 443
    if not isinstance(endpoint, str) or any(c in "?#" or c.isspace() or ord(c) < 32 for c in endpoint):
        return "-", 0
    try:
        url = urlparse(endpoint)
        host = url.hostname or ""
        if url.scheme not in {"http", "https"} or url.username is not None or url.netloc.endswith(":") or not is_service_host(host):
            return "-", 0
        port = url.port if url.port is not None else 443 if url.scheme == "https" else 80
    except ValueError:
        return "-", 0
    return (host, port) if 1 <= port <= 65535 else ("-", 0)


def load_configurations(config_path: str) -> list[BaseConfig]:
    """加载配置文件"""
    raw_configs = read_config(config_path)
    configurations: list[BaseConfig] = []
    multirag_count = 0
    id_count = 0

    for k, v in raw_configs.items():
        match k:
            case "multirag":
                # MultiRAG 主服务配置
                name = f"multirag_{multirag_count}"
                host = v.get("host", "localhost")
                http_port = v.get("http_port", 8123)
                secret_key = v.get("secret_key")
                admin_require_superuser = v.get("admin_require_superuser")

                config = MultiRAGServerConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=http_port,
                    service_type="multirag_server",
                    secret_key=secret_key,
                    admin_require_superuser=admin_require_superuser,
                    detail_func_name="check_multirag_server_alive",
                )
                configurations.append(config)
                id_count += 1
                multirag_count += 1

            case "postgresql":
                # PostgreSQL 数据库配置
                name = "postgresql"
                host = v.get("host", "localhost")
                port = v.get("port", 5432)
                username = v.get("user", "")
                password = v.get("password", "")
                dbname = v.get("dbname", "postgres")
                max_connections = v.get("max_connections")
                stale_timeout = v.get("stale_timeout")

                config = PostgreSQLConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=port,
                    username=username,
                    password=password,
                    dbname=dbname,
                    max_connections=max_connections,
                    stale_timeout=stale_timeout,
                    service_type="metadata",
                    meta_type="postgresql",
                    detail_func_name="get_database_status",
                )
                configurations.append(config)
                id_count += 1

            case "mysql":
                # MySQL 数据库配置（保留兼容）
                name = "mysql"
                host = v.get("host", "")
                port = v.get("port", 3306)
                username = v.get("user", "")
                password = v.get("password", "")
                config = MySQLConfig(
                    id=id_count, name=name, host=host, port=port, username=username, password=password, service_type="metadata", meta_type="mysql", detail_func_name="get_database_status"
                )
                configurations.append(config)
                id_count += 1

            case "milvus":
                # Milvus 向量数据库配置
                name = "milvus"
                hosts_url = v.get("hosts", "http://localhost:19530")

                # 解析 URL
                if hosts_url.startswith("http://") or hosts_url.startswith("https://"):
                    parsed = urlparse(hosts_url)
                    host = parsed.hostname or "localhost"
                    port = parsed.port or 19530
                else:
                    # 如果没有协议，尝试按 host:port 格式解析
                    parts = hosts_url.split(":", 1)
                    host = parts[0]
                    port = int(parts[1]) if len(parts) > 1 else 19530

                username = v.get("username")
                password = v.get("password")
                db_name = v.get("db_name")
                token = v.get("token")
                timeout = v.get("timeout")

                config = MilvusConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=port,
                    service_type="retrieval",
                    retrieval_type="milvus",
                    username=username,
                    password=password,
                    db_name=db_name,
                    token=token,
                    timeout=timeout,
                    detail_func_name="get_milvus_cluster_stats",
                )
                configurations.append(config)
                id_count += 1

            case "es":
                # Elasticsearch 配置
                if not v.get("hosts"):
                    # 如果 hosts 为空，跳过
                    logging.info("Elasticsearch configuration is empty, skipping...")
                    continue

                name = "elasticsearch"
                url = v["hosts"]
                parsed = urlparse(url)
                host = parsed.hostname or ""
                port = parsed.port or 9200
                username = v.get("username", "")
                password = v.get("password", "")
                config = ElasticsearchConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=port,
                    service_type="retrieval",
                    retrieval_type="elasticsearch",
                    username=username,
                    password=password,
                    detail_func_name="get_es_cluster_stats",
                )
                configurations.append(config)
                id_count += 1

            case "infinity":
                # Infinity 向量数据库配置
                name = "infinity"
                url = v["uri"]
                parts = url.split(":", 1)
                host = parts[0]
                port = int(parts[1])
                database = v.get("db_name", "default_db")
                config = InfinityConfig(id=id_count, name=name, host=host, port=port, service_type="retrieval", retrieval_type="infinity", db_name=database, detail_func_name="get_infinity_status")
                configurations.append(config)
                id_count += 1

            case "vastbase":
                # VastBase 向量数据库配置
                name = "vastbase"
                host = v.get("host", "127.0.0.1")
                port = v.get("port", 5433)
                database = v.get("database", "datav")
                user = v.get("user", "datav")
                password = v.get("password") or None
                db_schema = v.get("schema", "public")
                max_connections = v.get("max_connections")

                config = VastBaseConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=port,
                    service_type="retrieval",
                    retrieval_type="vastbase",
                    database=database,
                    user=user,
                    password=password,
                    db_schema=db_schema,
                    max_connections=max_connections,
                    detail_func_name="get_vastbase_status",
                )
                configurations.append(config)
                id_count += 1

            case "s3":
                host, port = _s3_service_address(v.get("endpoint_url") if isinstance(v, dict) else None)
                configurations.append(FileStoreConfig(id=id_count, name="s3", host=host, port=port, service_type="file_store", store_type="s3", detail_func_name="check_s3_alive"))
                id_count += 1

            case "minio":
                # MinIO 对象存储配置
                name = "minio"
                url = v["host"]
                parts = url.split(":", 1)
                host = parts[0]
                port = int(parts[1])
                user = v.get("user", "")
                password = v.get("password", "")
                region = v.get("region")
                workflow_bucket = v.get("workflow_bucket")

                config = MinioConfig(
                    id=id_count,
                    name=name,
                    host=host,
                    port=port,
                    user=user,
                    password=password,
                    region=region,
                    workflow_bucket=workflow_bucket,
                    service_type="file_store",
                    store_type="minio",
                    detail_func_name="check_minio_alive",
                )
                configurations.append(config)
                id_count += 1

            case "observability":
                tracing = ObservabilityConfig.model_validate(v)
                if not tracing.enabled:
                    continue
                try:
                    host, port, secure = tracing.grpc_target()
                except ValueError:
                    # Malformed endpoints are shown as unavailable without echoing the URL.
                    host, port, secure = "-", 0, False
                configurations.append(
                    TracingServiceConfig(id=id_count, name="jaeger", host=host, port=port, service_type=ServiceType.TRACING.value, detail_func_name="check_tracing_alive", secure=secure)
                )
                id_count += 1

            case "clickhouse":
                analytics = ClickHouseConfig.model_validate(v)
                if not analytics.enabled:
                    continue
                valid = is_service_host(analytics.host) and 1 <= analytics.http_port <= 65535
                configurations.append(
                    ClickHouseServiceConfig(
                        id=id_count,
                        name="clickhouse",
                        host=analytics.host if valid else "-",
                        port=analytics.http_port if valid else 0,
                        service_type=ServiceType.OLAP.value,
                        detail_func_name="check_olap_alive",
                        connection=analytics,
                    )
                )
                id_count += 1

            case "nats":
                configurations.append(
                    MessageQueueConfig(id=id_count, name="nats", host=v["host"], port=v.get("port", 4222), service_type="message_queue", mq_type="nats", detail_func_name="get_nats_info")
                )
                id_count += 1
            case "redis":
                # Redis 配置
                name = "redis"
                url = v["host"]
                parts = url.split(":", 1)
                host = parts[0]
                port = int(parts[1])
                password = v.get("password") or None
                db = v.get("db", 0)
                config = RedisConfig(id=id_count, name=name, host=host, port=port, password=password, database=db, service_type="cache", detail_func_name="get_redis_info")
                configurations.append(config)
                id_count += 1

            case "admin":
                # 管理后台配置（不加入服务列表，单独处理）
                pass

            case "task_executor":
                name: str = "task_executor"
                host: str = v.get("host", "")
                port: int = v.get("port", 0)
                message_queue_type: str = v.get("message_queue_type")
                config = TaskExecutorConfig(
                    id=id_count, name=name, host=host, port=port, message_queue_type=message_queue_type, service_type="task_executor", detail_func_name="check_task_executor_alive"
                )
                configurations.append(config)
                id_count += 1

            case _:
                # 其他配置项（如 oauth, authentication 等）跳过
                logging.debug(f"Skipping configuration key: {k}")
                continue

    logging.info(f"Loaded {len(configurations)} service configurations")
    return configurations
