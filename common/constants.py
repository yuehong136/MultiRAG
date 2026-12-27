import os
from enum import Enum, IntEnum, StrEnum

# Lexical and dense candidate scores, before the caller-specific reranker.
DEFAULT_FUSION_WEIGHTS = "0.001,1"

SERVICE_CONF = "service_conf.yaml"
MULTI_RAG_SERVICE_NAME = "multirag"
SANDBOX_ARTIFACT_BUCKET = os.environ.get("SANDBOX_ARTIFACT_BUCKET", "sandbox-artifacts")
SANDBOX_ARTIFACT_EXPIRE_DAYS = int(os.environ.get("SANDBOX_ARTIFACT_EXPIRE_DAYS", "7"))


class StatusEnum(Enum):
    VALID = "1"
    INVALID = "0"


class ActiveStatusEnum(Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


class ActiveEnum(Enum):
    ACTIVE = True
    INACTIVE = False


def canonical_model_type(value: str) -> str:
    """Keep persisted capability names and accept upstream ASR and vision selectors."""
    return {"asr": "speech2text", "vision": "image2text"}.get(value, value)


class LLMType(StrEnum):
    CHAT = "chat"
    EMBEDDING = "embedding"
    SPEECH2TEXT = "speech2text"
    IMAGE2TEXT = "image2text"
    ASR = SPEECH2TEXT
    VISION = IMAGE2TEXT
    RERANK = "rerank"
    TTS = "tts"
    OCR = "ocr"
    IMAGE_GENERATION = "image_generation"
    VIDEO_GENERATION = "video_generation"

    @classmethod
    def _missing_(cls, value: object) -> "LLMType | None":
        if isinstance(value, str) and (kind := canonical_model_type(value)) != value:
            return cls(kind)
        return None


class TaskStatus(StrEnum):
    UNSTART = "0"
    RUNNING = "1"
    CANCEL = "2"
    DONE = "3"
    FAIL = "4"
    SCHEDULE = "5"


VALID_TASK_STATUS = {TaskStatus.UNSTART, TaskStatus.RUNNING, TaskStatus.CANCEL, TaskStatus.DONE, TaskStatus.FAIL, TaskStatus.SCHEDULE}


class ConnectorTaskType(StrEnum):
    SYNC = "sync"
    PRUNE = "prune"


class ParserType(StrEnum):
    PRESENTATION = "presentation"
    LAWS = "laws"
    MANUAL = "manual"
    PAPER = "paper"
    RESUME = "resume"
    BOOK = "book"
    QA = "qa"
    TABLE = "table"
    NAIVE = "naive"
    PICTURE = "picture"
    ONE = "one"
    AUDIO = "audio"
    EMAIL = "email"
    KG = "knowledge_graph"
    TAG = "tag"


class FileSource(StrEnum):
    SALESFORCE = "salesforce"
    AZURE_BLOB = "azure_blob"
    LOCAL = ""
    KNOWLEDGEBASE = "knowledgebase"
    REST_API = "rest_api"
    RSS = "rss"
    S3 = "s3"
    NOTION = "notion"
    DISCORD = "discord"
    CONFLUENCE = "confluence"
    GMAIL = "gmail"
    GOOGLE_DRIVE = "google_drive"
    JIRA = "jira"
    SHAREPOINT = "sharepoint"
    SLACK = "slack"
    TEAMS = "teams"
    WEBDAV = "webdav"
    MOODLE = "moodle"
    DROPBOX = "dropbox"
    BOX = "box"
    R2 = "r2"
    OCI_STORAGE = "oci_storage"
    GOOGLE_CLOUD_STORAGE = "google_cloud_storage"
    AIRTABLE = "airtable"
    ASANA = "asana"
    GITHUB = "github"
    GITLAB = "gitlab"
    IMAP = "imap"
    BITBUCKET = "bitbucket"
    ZENDESK = "zendesk"
    SEAFILE = "seafile"
    BIGQUERY = "bigquery"
    MYSQL = "mysql"
    POSTGRESQL = "postgresql"
    MSSQL = "mssql"
    DINGTALK_AI_TABLE = "dingtalk_ai_table"
    ONEDRIVE = "onedrive"
    OUTLOOK = "outlook"


class MCPServerType(StrEnum):
    SSE = "sse"
    STREAMABLE_HTTP = "streamable-http"


VALID_MCP_SERVER_TYPES = {MCPServerType.SSE, MCPServerType.STREAMABLE_HTTP}


class PipelineTaskType(StrEnum):
    PARSE = "Parse"
    DOWNLOAD = "Download"
    RAPTOR = "RAPTOR"
    GRAPH_RAG = "GraphRAG"
    MINDMAP = "Mindmap"
    ARTIFACT = "Artifact"
    SKILL = "Skill"
    STRUCTURE_GRAPH = "StructureGraph"
    STRUCTURE_MINDMAP = "StructureMindmap"
    TIMELINE = "Timeline"
    SESSION_GRAPH = "SessionGraph"
    SESSION_ESSENCE = "SessionEssence"
    STRUCTURE = "Structure"
    MEMORY = "Memory"


STRUCTURE_TASKS = {
    "structure_graph": PipelineTaskType.STRUCTURE_GRAPH,
    "structure_mindmap": PipelineTaskType.STRUCTURE_MINDMAP,
    "timeline": PipelineTaskType.TIMELINE,
    "session_graph": PipelineTaskType.SESSION_GRAPH,
    "session_essence": PipelineTaskType.SESSION_ESSENCE,
    "structure": PipelineTaskType.STRUCTURE,
}

VALID_PIPELINE_TASK_TYPES = {
    *STRUCTURE_TASKS.values(),
    PipelineTaskType.PARSE,
    PipelineTaskType.DOWNLOAD,
    PipelineTaskType.RAPTOR,
    PipelineTaskType.GRAPH_RAG,
    PipelineTaskType.MINDMAP,
    PipelineTaskType.ARTIFACT,
    PipelineTaskType.SKILL,
}

PIPELINE_SPECIAL_PROGRESS_FREEZE_TASK_TYPES = {
    *STRUCTURE_TASKS,
    PipelineTaskType.RAPTOR.lower(),
    PipelineTaskType.GRAPH_RAG.lower(),
    PipelineTaskType.MINDMAP.lower(),
    PipelineTaskType.ARTIFACT.lower(),
    PipelineTaskType.SKILL.lower(),
}


class CustomEnum(Enum):
    @classmethod
    def valid(cls, value):
        try:
            cls(value)
            return True
        except BaseException:
            return False

    @classmethod
    def values(cls):
        return [member.value for member in cls.__members__.values()]

    @classmethod
    def names(cls):
        return [member.name for member in cls.__members__.values()]


class RetCode(IntEnum, CustomEnum):
    SUCCESS = 0
    NOT_EFFECTIVE = 10
    EXCEPTION_ERROR = 100
    ARGUMENT_ERROR = 101
    DATA_ERROR = 102
    OPERATING_ERROR = 103
    TIMEOUT_ERROR = 104
    CONNECTION_ERROR = 105
    RUNNING = 106
    RESOURCE_EXHAUSTED = 107
    PERMISSION_ERROR = 108
    AUTHENTICATION_ERROR = 109
    BAD_REQUEST = 400
    UNAUTHORIZED = 401
    SERVER_ERROR = 500
    FORBIDDEN = 403
    NOT_FOUND = 404
    CONFLICT = 409


# Storage enum for storage factory
class Storage(Enum):
    MINIO = 1
    AZURE_SPN = 2
    AZURE_SAS = 3
    AWS_S3 = 4
    OSS = 5
    OPENDAL = 6
    GCS = 7


class MemoryType(Enum):
    """Memory类型枚举，使用位标志表示

    支持组合多种类型，如：5 = RAW(1) + EPISODIC(4) 表示同时启用raw和episodic
    """

    RAW = 0b0001  # 1 << 0 = 1 (0b00000001) - 原始记忆
    SEMANTIC = 0b0010  # 1 << 1 = 2 (0b00000010) - 语义记忆
    EPISODIC = 0b0100  # 1 << 2 = 4 (0b00000100) - 情景记忆
    PROCEDURAL = 0b1000  # 1 << 3 = 8 (0b00001000) - 程序性记忆


class MemoryStorageType(StrEnum):
    """Memory存储类型枚举"""

    TABLE = "table"
    GRAPH = "graph"


class ForgettingPolicy(StrEnum):
    """遗忘策略枚举"""

    FIFO = "FIFO"  # 先进先出
    LRU = "LRU"  # 最近最少使用


class TenantPermission(StrEnum):
    """租户权限枚举"""

    ME = "me"
    TEAM = "team"


# environment
# ENV_STRONG_TEST_COUNT = "STRONG_TEST_COUNT"
# ENV_RAGFLOW_SECRET_KEY = "RAGFLOW_SECRET_KEY"
# ENV_REGISTER_ENABLED = "REGISTER_ENABLED"
# ENV_DOC_ENGINE = "DOC_ENGINE"
# ENV_SANDBOX_ENABLED = "SANDBOX_ENABLED"
# ENV_SANDBOX_HOST = "SANDBOX_HOST"
# ENV_MAX_CONTENT_LENGTH = "MAX_CONTENT_LENGTH"
# ENV_COMPONENT_EXEC_TIMEOUT = "COMPONENT_EXEC_TIMEOUT"
# ENV_TRINO_USE_TLS = "TRINO_USE_TLS"
# ENV_MAX_FILE_NUM_PER_USER = "MAX_FILE_NUM_PER_USER"
# ENV_MACOS = "MACOS"
# ENV_RAGFLOW_DEBUGPY_LISTEN = "RAGFLOW_DEBUGPY_LISTEN"
# ENV_WERKZEUG_RUN_MAIN = "WERKZEUG_RUN_MAIN"
# ENV_DISABLE_SDK = "DISABLE_SDK"
# ENV_ENABLE_TIMEOUT_ASSERTION = "ENABLE_TIMEOUT_ASSERTION"
# ENV_LOG_LEVELS = "LOG_LEVELS"
# ENV_TENSORRT_DLA_SVR = "TENSORRT_DLA_SVR"
# ENV_OCR_GPU_MEM_LIMIT_MB = "OCR_GPU_MEM_LIMIT_MB"
# ENV_OCR_ARENA_EXTEND_STRATEGY = "OCR_ARENA_EXTEND_STRATEGY"
# ENV_MAX_CONCURRENT_PROCESS_AND_EXTRACT_CHUNK = "MAX_CONCURRENT_PROCESS_AND_EXTRACT_CHUNK"
# ENV_MAX_MAX_CONCURRENT_CHATS = "MAX_CONCURRENT_CHATS"
# ENV_RAGFLOW_MCP_BASE_URL = "RAGFLOW_MCP_BASE_URL"
# ENV_RAGFLOW_MCP_HOST = "RAGFLOW_MCP_HOST"
# ENV_RAGFLOW_MCP_PORT = "RAGFLOW_MCP_PORT"
# ENV_RAGFLOW_MCP_LAUNCH_MODE = "RAGFLOW_MCP_LAUNCH_MODE"
# ENV_RAGFLOW_MCP_HOST_API_KEY = "RAGFLOW_MCP_HOST_API_KEY"
# ENV_MINERU_EXECUTABLE = "MINERU_EXECUTABLE"
# ENV_MINERU_APISERVER = "MINERU_APISERVER"
# ENV_MINERU_OUTPUT_DIR = "MINERU_OUTPUT_DIR"
# ENV_MINERU_BACKEND = "MINERU_BACKEND"
# ENV_MINERU_DELETE_OUTPUT = "MINERU_DELETE_OUTPUT"
# ENV_DOCLING_SERVER_URL = "DOCLING_SERVER_URL"
# ENV_DOCLING_OUTPUT_DIR = "DOCLING_OUTPUT_DIR"
# ENV_DOCLING_DELETE_OUTPUT = "DOCLING_DELETE_OUTPUT"
# ENV_TCADP_OUTPUT_DIR = "TCADP_OUTPUT_DIR"
# ENV_LM_TIMEOUT_SECONDS = "LM_TIMEOUT_SECONDS"
# ENV_LLM_MAX_RETRIES = "LLM_MAX_RETRIES"
# ENV_LLM_BASE_DELAY = "LLM_BASE_DELAY"
# ENV_OLLAMA_KEEP_ALIVE = "OLLAMA_KEEP_ALIVE"
# ENV_DOC_BULK_SIZE = "DOC_BULK_SIZE"
# ENV_EMBEDDING_BATCH_SIZE = "EMBEDDING_BATCH_SIZE"
# ENV_MAX_CONCURRENT_TASKS = "MAX_CONCURRENT_TASKS"
# ENV_MAX_CONCURRENT_CHUNK_BUILDERS = "MAX_CONCURRENT_CHUNK_BUILDERS"
# ENV_MAX_CONCURRENT_MINIO = "MAX_CONCURRENT_MINIO"
# ENV_WORKER_HEARTBEAT_TIMEOUT = "WORKER_HEARTBEAT_TIMEOUT"
# ENV_TRACE_MALLOC_ENABLED = "TRACE_MALLOC_ENABLED"

# Core settings constants
PAGERANK_FLD = "pagerank_fea"
SVR_QUEUE_NAME = "multi_rag_svr_queue"
SVR_CONSUMER_GROUP_NAME = "multi_rag_svr_task_broker"
TAG_FLD = "tag_feas"

# Parsing uses a page-index upper bound; task metadata uses a separate marker
# so non-page tasks never collide with a user-selected page range.
MAXIMUM_PAGE_NUMBER = 100_000
MAXIMUM_TASK_PAGE_NUMBER = MAXIMUM_PAGE_NUMBER * 1_000


MINERU_ENV_KEYS = ["MINERU_APISERVER", "MINERU_OUTPUT_DIR", "MINERU_BACKEND", "MINERU_SERVER_URL", "MINERU_DELETE_OUTPUT"]
MINERU_DEFAULT_CONFIG = {
    "MINERU_APISERVER": "",
    "MINERU_OUTPUT_DIR": "",
    "MINERU_BACKEND": "pipeline",
    "MINERU_SERVER_URL": "",
    "MINERU_DELETE_OUTPUT": 1,
}

MISTRAL_OCR_DEFAULT_CONFIG = {
    "MISTRAL_OCR_BASE_URL": "https://api.mistral.ai/v1",
    "MISTRAL_OCR_API_KEY": "",
    "MISTRAL_OCR_TABLE_FORMAT": "html",
    "MISTRAL_OCR_KEEP_HEADER_FOOTER": 0,
}
MISTRAL_OCR_ENV_KEYS = list(MISTRAL_OCR_DEFAULT_CONFIG)

PADDLEOCR_DEFAULT_BASE_URL = "https://paddleocr.aistudio-app.com"
PADDLEOCR_ENV_KEYS = ["PADDLEOCR_BASE_URL", "PADDLEOCR_API_URL", "PADDLEOCR_ACCESS_TOKEN", "PADDLEOCR_ALGORITHM"]
PADDLEOCR_DEFAULT_CONFIG = {
    "PADDLEOCR_BASE_URL": "",
    "PADDLEOCR_API_URL": "",
    "PADDLEOCR_ACCESS_TOKEN": None,
    "PADDLEOCR_ALGORITHM": "PaddleOCR-VL",
}

OPENDATALOADER_ENV_KEYS = ["OPENDATALOADER_APISERVER"]
OPENDATALOADER_DEFAULT_CONFIG = {
    "OPENDATALOADER_APISERVER": "",
}

DOCLING_ENV_KEYS = ["DOCLING_SERVER_URL", "DOCLING_OUTPUT_DIR", "DOCLING_DELETE_OUTPUT"]
DOCLING_DEFAULT_CONFIG = {
    "DOCLING_SERVER_URL": "",
    "DOCLING_OUTPUT_DIR": "",
    "DOCLING_DELETE_OUTPUT": 1,
}

SOMARK_ENV_KEYS = [
    "SOMARK_BASE_URL",
    "SOMARK_API_KEY",
    "SOMARK_IMAGE_FORMAT",
    "SOMARK_FORMULA_FORMAT",
    "SOMARK_TABLE_FORMAT",
    "SOMARK_CS_FORMAT",
    "SOMARK_ENABLE_TEXT_CROSS_PAGE",
    "SOMARK_ENABLE_TABLE_CROSS_PAGE",
    "SOMARK_ENABLE_TITLE_LEVEL_RECOGNITION",
    "SOMARK_ENABLE_INLINE_IMAGE",
    "SOMARK_ENABLE_TABLE_IMAGE",
    "SOMARK_ENABLE_IMAGE_UNDERSTANDING",
    "SOMARK_KEEP_HEADER_FOOTER",
]
SOMARK_DEFAULT_CONFIG = {
    "SOMARK_BASE_URL": "https://somark.cn/api/v1",
    "SOMARK_API_KEY": "",
    "SOMARK_IMAGE_FORMAT": "url",
    "SOMARK_FORMULA_FORMAT": "latex",
    "SOMARK_TABLE_FORMAT": "html",
    "SOMARK_CS_FORMAT": "image",
    "SOMARK_ENABLE_TEXT_CROSS_PAGE": 0,
    "SOMARK_ENABLE_TABLE_CROSS_PAGE": 0,
    "SOMARK_ENABLE_TITLE_LEVEL_RECOGNITION": 0,
    "SOMARK_ENABLE_INLINE_IMAGE": 1,
    "SOMARK_ENABLE_TABLE_IMAGE": 1,
    "SOMARK_ENABLE_IMAGE_UNDERSTANDING": 1,
    "SOMARK_KEEP_HEADER_FOOTER": 0,
}
