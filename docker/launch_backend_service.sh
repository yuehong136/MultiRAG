#!/usr/bin/env bash
set -e

usage() {
    cat <<USAGE
Usage: $0 [multirag|task_executor|admin|data_sync|all]...

Without arguments, starts multirag and task_executor.
  multirag       Start the Python API (also: ragflow, server, webserver)
  task_executor  Start WS workers (default: 1)
  admin          Start the Python admin API
  data_sync      Start the data source sync service
  all            Start all four services

API_PROXY_SCHEME=go starts the Go API from bin/server_main.
API_PROXY_SCHEME=hybrid starts both APIs. Python is the default.
USAGE
}

start_api=0
start_workers=0
start_admin=0
start_sync=0

if [[ $# -eq 0 ]]; then
    set -- multirag task_executor
fi

for service in "$@"; do
    case "$service" in
        multirag|ragflow|server|webserver) start_api=1 ;;
        task_executor|task-executor|taskexecutor) start_workers=1 ;;
        admin|admin_server|admin-server) start_admin=1 ;;
        data_sync|data-sync|datasync) start_sync=1 ;;
        all) start_api=1; start_workers=1; start_admin=1; start_sync=1 ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "Unknown service type: $service" >&2
            usage >&2
            exit 1
            ;;
    esac
done

cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}"
export NLTK_DATA="${NLTK_DATA:-$PWD/nltk_data}"
scheme="${API_PROXY_SCHEME:-python}"
case "$scheme" in
    python|go|hybrid) ;;
    *) echo "Unknown API_PROXY_SCHEME: $scheme" >&2; exit 2 ;;
esac
if (( start_api )) && [[ "$scheme" != python && ! -x bin/server_main ]]; then
    echo "Go API binary missing: bin/server_main" >&2
    exit 1
fi

# Resolve the interpreter only when at least one Python process will start.
if [[ "$scheme" != go ]] || (( start_workers || start_admin || start_sync )); then
    python=$(uv run --no-sync python -c 'import sys; print(sys.executable)')
fi
workers=${WS:-1}
if [[ "$workers" =~ ^[0-9]+$ ]] && (( 10#$workers > 0 )); then
    workers=$((10#$workers))
else
    workers=1
fi

pids=()

cleanup() {
    if (( ${#pids[@]} )); then
        kill -TERM "${pids[@]}" 2>/dev/null || true
        wait "${pids[@]}" 2>/dev/null || true
    fi
}

trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

run_service() {
    local label=$1 child= attempt exit_code
    shift
    # Forward termination to the current child or retry timer and reap it.
    trap 'if [[ -n "$child" ]]; then kill -TERM "$child" 2>/dev/null || true; wait "$child" 2>/dev/null || true; fi; exit 0' TERM INT

    for ((attempt = 1; attempt <= 5; attempt++)); do
        echo "Starting $label (attempt $attempt/5)"
        "$@" &
        child=$!
        exit_code=0
        wait "$child" || exit_code=$?
        child=
        if (( exit_code == 0 )); then
            return 0
        fi

        echo "$label exited with status $exit_code" >&2
        if (( attempt < 5 )); then
            sleep 2 &
            child=$!
            wait "$child"
            child=
        fi
    done
    return "$exit_code"
}

if (( start_api )) && [[ "$scheme" != go ]]; then
    # Other services may query the schema as soon as they start.
    "$python" -c 'from api.db.schema_bootstrap import bootstrap_database_schema; bootstrap_database_schema()' &
    pids=("$!")
    wait "${pids[0]}"
    pids=()
    run_service "API" "$python" -m api.multirag_server &
    pids+=("$!")
fi

if (( start_api )) && [[ "$scheme" != python ]]; then
    run_service "Go API" bin/server_main &
    pids+=("$!")
fi

if (( start_workers )); then
    for ((worker = 0; worker < workers; worker++)); do
        run_service "worker $worker" "$python" -m core.svr.task_executor -i "$worker" &
        pids+=("$!")
    done
fi

if (( start_admin )); then
    run_service "admin API" "$python" admin/server/admin_server.py &
    pids+=("$!")
fi

if (( start_sync )); then
    run_service "data sync" "$python" -m core.svr.sync_data_source &
    pids+=("$!")
fi

# Poll all jobs so failure of any service stops a multi-service launch.
# macOS ships a Bash version without wait -n.
while (( ${#pids[@]} )); do
    for index in "${!pids[@]}"; do
        pid=${pids[$index]}
        if ! kill -0 "$pid" 2>/dev/null; then
            unset 'pids[index]'
            wait "$pid"
        fi
    done
    if (( ${#pids[@]} )); then
        sleep 0.2
    fi
done
