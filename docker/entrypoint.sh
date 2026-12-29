#!/usr/bin/env bash

###############################################################################
# MultiRAG 容器入口脚本（增强版）                                             #
# --------------------------------------------------------------------------- #
# 主要特性                                                                    #
#   1. 通过命令行参数灵活启停 Redis、API Server 与 TaskExecutor 组件          #
#   2. 自动生成 ≤32 字符的 HOST_ID，若超长则取主机名 MD5，保证唯一稳定         #
#   3. **保留默认宽容模式**：脚本不会因单个命令失败而直接退出（可通过         #
#      环境变量 STRICT_MODE=1 再显式开启 "set -euo pipefail"）                #
#   4. TaskExecutor 进程使用 jemalloc 预加载，崩溃后 1 秒内自动重启           #
#   5. 捕获 SIGTERM/SIGINT，实现 Docker/K8s 优雅关停                          #
#   6. 兼容 WS 环境变量，也支持 --workers / --consumer-no-beg/end 精细控制     #
###############################################################################

# --------------------------- 可选严格模式 -----------------------------------
# 若需要在 CI/CD 等环境保证启动脚本一旦出错立即失败，可在 docker run 时
# 传入 "-e STRICT_MODE=1"，脚本将启用 "set -euo pipefail"。
if [[ "${STRICT_MODE:-0}" -eq 1 ]]; then
  set -euo pipefail
fi

# --------------------------- 默认参数 ---------------------------------------
PY=${PYTHON_BIN:-python3}       # Python 可执行文件，可通过环境变量 PYTHON_BIN 覆盖
ENABLE_REDIS="${ENABLE_REDIS:-1}"  # 是否启动 Redis（外部 Redis 可设为 0）
ENABLE_SERVER=1                # 是否启动 api.multirag_server
ENABLE_TASKEXECUTOR=1          # 是否启动 TaskExecutor
ENABLE_DATASYNC=1              # 是否启动数据源同步服务
ENABLE_ADMINSERVER=1           # 是否启动 admin server（默认启动）
ENABLE_WEBSERVER="${ENABLE_WEBSERVER:-1}"  # 是否启动 Nginx（默认启动）
MIGRATION_FLAG=""
INIT_SUPERUSER_ARGS=""         # 超级用户初始化参数（默认不初始化）
WORKERS="${WS:-1}"            # TaskExecutor 数量，默认取 WS 环境变量，否则 1
CONSUMER_NO_BEG=0              # 消费者 ID 起始（含）
CONSUMER_NO_END=0              # 消费者 ID 结束（不含） - 为 0 表示未指定区间
REDIS_CONF="${REDIS_CONF_PATH:-/etc/redis/redis.conf}"   # Redis 配置文件路径
API_PROXY_SCHEME="${API_PROXY_SCHEME:-python}"           # python | hybrid | go
LD_LIBRARY_PATH="/usr/lib/x86_64-linux-gnu/"             # jemalloc 依赖
export LD_LIBRARY_PATH

# --------------------------- HOST_ID 逻辑 -----------------------------------
_current_hostname="$(hostname)"
if [[ ${#_current_hostname} -le 32 ]]; then
  HOST_ID="${_current_hostname}"
else
  HOST_ID="$(printf "%s" "${_current_hostname}" | md5sum | awk '{print $1}')"
fi

# --------------------------- 帮助信息 ---------------------------------------
usage() {
  cat <<EOF
Usage: $0 [options]

  --disable-redis                 不启动 Redis
  --disable-server                不启动 api.multirag_server
  --disable-taskexecutor          不启动 TaskExecutor
  --disable-datasync              不启动数据源同步服务
  --disable-webserver             不启动 Nginx（Web Server）
  --enable-adminserver            启动 Admin Server（默认启动）
  --init-superuser                初始化超级用户
  --migrate                       在启动各服务前创建或迁移 PostgreSQL 表结构
  --workers=<num>                 TaskExecutor 数量（默认读取 WS 或 1）
  --consumer-no-beg=<num>         消费者 ID 起始（含）
  --consumer-no-end=<num>         消费者 ID 结束（不含）
  --host-id=<string>              手动指定 HOST_ID
  -h | --help                     显示此帮助

环境变量配置超级用户:
  DEFAULT_SUPERUSER_NICKNAME      超级用户昵称（默认: admin）
  DEFAULT_SUPERUSER_EMAIL         超级用户邮箱（默认: admin@datav.com）
  DEFAULT_SUPERUSER_PASSWORD      超级用户密码（默认: admin）
EOF
  exit 0
}

# --------------------------- 解析命令行参数 ---------------------------------
for arg in "$@"; do
  case $arg in
    --disable-redis)        ENABLE_REDIS=0 ; shift ;;
    --disable-server)       ENABLE_SERVER=0 ; shift ;;
    --disable-taskexecutor) ENABLE_TASKEXECUTOR=0 ; shift ;;
    --disable-datasync)     ENABLE_DATASYNC=0 ; shift ;;
    --disable-webserver)    ENABLE_WEBSERVER=0 ; shift ;;
    --enable-adminserver)   ENABLE_ADMINSERVER=1 ; shift ;;
    --migrate)              MIGRATION_FLAG=--migrate ; shift ;;
    --init-superuser)       INIT_SUPERUSER_ARGS="--init-superuser" ; shift ;;
    --workers=*)            WORKERS="${arg#*=}" ; shift ;;
    --consumer-no-beg=*)    CONSUMER_NO_BEG="${arg#*=}" ; shift ;;
    --consumer-no-end=*)    CONSUMER_NO_END="${arg#*=}" ; shift ;;
    --host-id=*)            HOST_ID="${arg#*=}" ; shift ;;
    -h|--help)              usage ;;
    *)                      echo "未知参数: $arg" ; usage ;;
  esac
done

# --------------------------- 函数定义 ---------------------------------------
start_nginx() {
  # 根据 API_PROXY_SCHEME 选择对应的 nginx 站点配置
  # 三套配置内置在镜像中（见 Dockerfile），运行时拷贝为生效的 multirag.conf
  #   python  -> multirag.conf.python  (Python API 8123 / admin 8130)
  #   go      -> multirag.conf.golang   (Go API 8127 / admin 8132)
  #   hybrid  -> multirag.conf.hybrid   (按端点分流 Python/Go，结构对齐 ragflow)
  local NGINX_CONF_DIR="/etc/nginx/conf.d"
  local SELECTED=""
  case "${API_PROXY_SCHEME}" in
    go)     SELECTED="multirag.conf.golang" ;;
    hybrid) SELECTED="multirag.conf.hybrid" ;;
    *)      SELECTED="multirag.conf.python" ;;
  esac
  if [[ ! -f "${NGINX_CONF_DIR}/${SELECTED}" ]]; then
    echo "[entrypoint] 缺少 Nginx 站点配置: ${SELECTED}" >&2
    return 1
  fi
  if ! cp -f "${NGINX_CONF_DIR}/${SELECTED}" "${NGINX_CONF_DIR}/multirag.conf"; then
    echo "[entrypoint] 无法应用 Nginx 配置: ${SELECTED}" >&2
    return 1
  fi
  echo "[entrypoint] 应用 Nginx 配置: ${SELECTED} (API_PROXY_SCHEME=${API_PROXY_SCHEME})"
  echo "[entrypoint] 启动 Nginx..."
  /usr/sbin/nginx -c /etc/nginx/nginx.conf
}

start_redis() {
  echo "[entrypoint] 启动 Redis -> ${REDIS_CONF}"
  redis-server "${REDIS_CONF}" &
}

function task_exe() {
  local cid="$1"
  local hid="$2"
  local jemalloc="$(pkg-config --variable=libdir jemalloc)/libjemalloc.so"
  echo "[entrypoint] TaskExecutor ${hid}_${cid} 启动..."
  while true; do
    LD_PRELOAD="${jemalloc}" "${PY}" -m core.svr.task_executor -i "${hid}_${cid}" -t common &
    wait
    sleep 1
  done &
}

wait_for_server() {
  local url="$1"
  local name="$2"
  local max_retries=60
  local retry=0
  echo "[entrypoint] 等待 ${name} 就绪 (${url})..."
  while ! curl -sf "${url}" > /dev/null 2>&1; do
    retry=$((retry + 1))
    if (( retry >= max_retries )); then
      echo "[entrypoint] 警告: 等待 ${name} 超时，继续启动..."
      return 1
    fi
    sleep 1
  done
  echo "[entrypoint] ${name} 已就绪"
  return 0
}

start_server() {
  if [[ "${API_PROXY_SCHEME}" == "go" ]]; then
    while true; do
      echo "[entrypoint] 尝试启动 Go API..."
      bin/multirag_server --api
      echo "[entrypoint] Go API 已退出，准备重启"
      sleep 1
    done
  elif [[ "${API_PROXY_SCHEME}" == "hybrid" ]]; then
    while true; do
      echo "[entrypoint] 尝试启动 MultiRAG Python server..."
      "${PY}" -m api.multirag_server ${INIT_SUPERUSER_ARGS}
      echo "[entrypoint] MultiRAG Python server 已退出，准备重启"
      sleep 1
    done &

    while true; do
      echo "[entrypoint] 等待 Python server 就绪后启动 Go API..."
      wait_for_server "http://127.0.0.1:8123/api/v1/system/healthz" "multirag_server"
      echo "[entrypoint] 启动 Go API (hybrid 模式)..."
      bin/multirag_server --api
      echo "[entrypoint] Go API 已退出，准备重启"
      sleep 1
    done &

    wait
  else
    while true; do
      echo "[entrypoint] 尝试启动 MultiRAG Python server..."
      "${PY}" -m api.multirag_server ${INIT_SUPERUSER_ARGS}
      echo "[entrypoint] MultiRAG Python server 已退出，准备重启"
      sleep 1
    done
  fi
}

start_admin_server() {
  while true; do
    echo "[entrypoint] 尝试启动 Admin Python server..."
    "${PY}" admin/server/admin_server.py
    echo "[entrypoint] Admin Python server 已退出，准备重启"
    sleep 1
  done &

  if [[ "${API_PROXY_SCHEME}" == "hybrid" || "${API_PROXY_SCHEME}" == "go" ]]; then
    while true; do
      echo "[entrypoint] 等待 Python Admin Server 就绪后启动 Go Admin Server..."
      wait_for_server "http://127.0.0.1:8130/api/v1/admin/ping" "admin_server"
      echo "[entrypoint] 启动 Go Admin Server..."
      bin/multirag_server --admin
      echo "[entrypoint] Go Admin Server 已退出，准备重启"
      sleep 1
    done &
  fi
}

ensure_docling() {
  [[ "${USE_DOCLING}" == "true" ]] || { echo "[entrypoint] docling 功能未启用（USE_DOCLING!=true）"; return 0; }

  DOCLING_PIN="${DOCLING_VERSION:-==2.71.0}"
  "${PY}" -c "import importlib.util,sys; sys.exit(0 if importlib.util.find_spec('docling') else 1)" \
    || uv pip install -i https://pypi.tuna.tsinghua.edu.cn/simple --extra-index-url https://pypi.org/simple --no-cache-dir "docling${DOCLING_PIN}"
}

ensure_db_init() {
  echo "[entrypoint] 检查数据库 schema ${MIGRATION_FLAG}"
  if ! "${PY}" -m api.db.schema_bootstrap ${MIGRATION_FLAG:+"$MIGRATION_FLAG"}; then
    echo "[entrypoint] 数据库引导失败，停止启动服务" >&2
    return 1
  fi
  echo "[entrypoint] 数据库引导完成"
}

_term() {
  echo "[entrypoint] 收到终止信号，清理子进程..."
  pkill -TERM -P $$ || true
  wait
  exit 0
}
trap _term SIGTERM SIGINT

# --------------------------- 配置文件生成 -----------------------------------
# 从模板生成 service_conf.yaml，支持环境变量替换
# 参考 ragflow 的做法：模板内置在镜像中，每次启动都重新生成
#
# 环境变量控制：
#   SKIP_CONFIG_GENERATE=1  跳过配置生成（运维直接挂载配置文件时使用）
#   MULTIRAG_RENDER_CONFIG_ONLY=1  仅生成配置后退出（验证/排障使用）
#
generate_config() {
  local CONF_DIR="${MULTIRAG_CONF_DIR:-/multirag/configs}"
  local TEMPLATE_DIR="${MULTIRAG_TEMPLATE_DIR:-/multirag/docker}"
  local TEMPLATE_FILE="${TEMPLATE_DIR}/service_conf.yaml.template"
  local CONF_FILE="${CONF_DIR}/service_conf.yaml"

  # 如果设置了跳过配置生成，直接返回（运维直接挂载配置文件的场景）
  if [[ "${SKIP_CONFIG_GENERATE:-0}" == "1" ]]; then
    echo "[entrypoint] SKIP_CONFIG_GENERATE=1，跳过配置生成"
    return 0
  fi

  # 检查模板文件是否存在
  if [[ ! -f "${TEMPLATE_FILE}" ]]; then
    echo "[entrypoint] 模板文件不存在: ${TEMPLATE_FILE}，跳过配置生成"
    return 0
  fi

  # 从模板生成配置文件。使用 Python 做受控的 ${VAR:-default} 替换，既支持
  # 空默认值，也保留 YAML 中原有的引号；禁止使用 eval，避免值被再次解释。
  echo "[entrypoint] 从模板生成配置文件: ${TEMPLATE_FILE} -> ${CONF_FILE}"
  if ! "${PY}" - "${TEMPLATE_FILE}" "${CONF_FILE}" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")
template_path = Path(sys.argv[1])
output_path = Path(sys.argv[2])
template = template_path.read_text(encoding="utf-8")


def yaml_context(source: str, position: int) -> str:
    """Return the YAML quoting context at a placeholder position."""
    state = "plain"
    index = source.rfind("\n", 0, position) + 1

    while index < position:
        char = source[index]
        if state == "plain":
            if char == "#":
                return "comment"
            if char == "'":
                state = "single"
            elif char == '"':
                state = "double"
        elif state == "single" and char == "'":
            if index + 1 < position and source[index + 1] == "'":
                index += 1
            else:
                state = "plain"
        elif state == "double":
            if char == "\\":
                index += 1
            elif char == '"':
                state = "plain"
        index += 1

    return state


def render_environment_value(variable_name: str, value: str, default: str, context: str) -> str:
    if any(ord(char) < 32 for char in value):
        raise ValueError(f"{variable_name} contains unsupported control characters")

    if context == "single":
        return value.replace("'", "''")
    if context == "double":
        return json.dumps(value, ensure_ascii=False)[1:-1]

    stripped_default = default.strip()
    if re.fullmatch(r"[+-]?\d+", stripped_default):
        if not re.fullmatch(r"[+-]?\d+", value.strip()):
            raise ValueError(f"{variable_name} must be an integer")
        return str(int(value, 10))

    if stripped_default.lower() in {"true", "false"}:
        if value.strip().lower() not in {"true", "false"}:
            raise ValueError(f"{variable_name} must be true or false")
        return value.strip().lower()

    # JSON strings are valid YAML scalars and safely preserve punctuation.
    return json.dumps(value, ensure_ascii=False)


def replace_default(match: re.Match[str]) -> str:
    variable_name = match.group(1)
    value = os.environ.get(variable_name)
    if not value:
        return match.group(2)

    if variable_name == "MINIO_HOST":
        value = value.strip()
        if value.count(":") > 1 and not value.startswith("["):
            value = f"[{value}]"
        if ":" not in value or value.endswith("]"):
            value += ":9000"

    context = yaml_context(template, match.start())
    if context == "comment":
        return match.group(0)
    return render_environment_value(variable_name, value, match.group(2), context)


rendered = pattern.sub(replace_default, template)
output_path.parent.mkdir(parents=True, exist_ok=True)
output_path.write_text(rendered, encoding="utf-8")
PY
  then
    echo "[entrypoint] 配置文件生成失败" >&2
    return 1
  fi
  echo "[entrypoint] 配置文件生成完成"
}

# --------------------------- 启动流程 ---------------------------------------
# 生成配置文件（从模板）
if ! generate_config; then
  exit 1
fi

if [[ "${MULTIRAG_RENDER_CONFIG_ONLY:-0}" == "1" ]]; then
  exit 0
fi

if [[ "${API_PROXY_SCHEME}" == "go" || "${API_PROXY_SCHEME}" == "hybrid" ]]; then
  if [[ "${ENABLE_SERVER}" -eq 1 && ! -x bin/multirag_server ]]; then
    echo "[entrypoint] Go API binary missing: bin/multirag_server" >&2
    exit 1
  fi
  if [[ "${ENABLE_ADMINSERVER}" -eq 1 && ! -x bin/multirag_server ]]; then
    echo "[entrypoint] Go admin binary missing: bin/multirag_server" >&2
    exit 1
  fi
fi

ensure_docling

if ! ensure_db_init; then
  exit 1
fi

# 启动 Nginx（优先启动，作为统一入口）
if [[ "${ENABLE_WEBSERVER}" -eq 1 ]]; then
  start_nginx || exit 1
fi

if [[ "${ENABLE_REDIS}" -eq 1 ]]; then
  start_redis
fi

if [[ "${ENABLE_ADMINSERVER}" -eq 1 ]]; then
  start_admin_server
fi

if [[ "${ENABLE_DATASYNC}" -eq 1 ]]; then
  echo "[entrypoint] 启动数据源同步服务..."
  while true; do
    "${PY}" -m core.svr.sync_data_source &
    wait
    sleep 1
  done &
fi

if [[ "${ENABLE_TASKEXECUTOR}" -eq 1 ]]; then
  if (( CONSUMER_NO_END > CONSUMER_NO_BEG )); then
    echo "[entrypoint] 启动 TaskExecutors (ID 区间 [${CONSUMER_NO_BEG}, ${CONSUMER_NO_END}))，Host=${HOST_ID}"
    for (( i=CONSUMER_NO_BEG; i<CONSUMER_NO_END; i++ )); do
      task_exe "${i}" "${HOST_ID}"
    done
  else
    echo "[entrypoint] 启动 ${WORKERS} 个 TaskExecutor，Host=${HOST_ID}"
    for (( i=0; i<WORKERS; i++ )); do
      task_exe "${i}" "${HOST_ID}"
    done
  fi
fi

if [[ "${ENABLE_SERVER}" -eq 1 ]]; then
  start_server
else
  wait
fi
